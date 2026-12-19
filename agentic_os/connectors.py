"""Connections to outside services, with credentials the agents never see.

The user pastes an access token into the dashboard once. It is kept in
.aos/connections.json (readable only by the owner) and used by the kernel when an
agent calls a connector tool. Agents see tool results, never the token, and it is
never written to the audit log.

LinkedIn (raw HTTPS, no SDK):
- linkedin_profile: the member's own profile, via the Member Data Portability API
  (Member Snapshot). LinkedIn offers this only to members whose profile location is
  in the EU/EEA or Switzerland. Token scope: r_dma_portability_self_serve.
- linkedin_post: publish a text post as the member, via the Posts API. Token
  scopes: openid profile w_member_social. The kernel asks the user to approve
  every post before it is sent.

LinkedIn doesn't let ordinary developer apps edit a profile, so there's no tool for
that: agents draft, the user pastes.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

API = "https://api.linkedin.com"
SNAPSHOT_VERSION = "202312"  # the only version the Member Snapshot API accepts
PROFILE_DOMAINS = ["PROFILE", "POSITIONS", "EDUCATION", "SKILLS", "CERTIFICATIONS",
                   "LANGUAGES", "PROJECTS", "HONORS", "COURSES"]
MAX_PROFILE_CHARS = 30_000

# (status, headers, body) for a request; tests replace it.
Http = Callable[[str, str, dict, bytes | None], tuple[int, dict, bytes]]


class ConnectorError(Exception):
    pass


def urllib_http(method: str, url: str, headers: dict, body: bytes | None
                ) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()


class Secrets:
    """A small JSON file only the owner can read."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except json.JSONDecodeError:
            return {}

    def put(self, name: str, value: dict | None) -> None:
        with self._lock:
            data = self.load()
            if value is None:
                data.pop(name, None)
            else:
                data[name] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            tmp.replace(self.path)


def _error_text(status: int, body: bytes) -> str:
    try:
        data = json.loads(body)
        msg = data.get("message") or data.get("error_description") or data.get("error")
    except (json.JSONDecodeError, AttributeError):
        msg = None
    return f"HTTP {status}: {msg or body[:200].decode(errors='replace')}"


MAX_IMAGES = 20  # LinkedIn's limit for one post
MAX_IMAGE_BYTES = 20 * 2**20  # ours: LinkedIn limits pixels (36 MP), not bytes


def image_kind(data: bytes) -> str | None:
    """jpg, png or gif (the formats LinkedIn takes), from the file's first bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"GIF8":
        return "gif"
    return None


class LinkedIn:
    KINDS = ("profile", "post")

    def __init__(self, secrets: Secrets, http: Http | None = None, sleep=time.sleep):
        self.secrets = secrets
        self.http = http or urllib_http
        self.sleep = sleep
        self._posts_version: str | None = None

    # -- connection management (dashboard / API; never exposed to agents) ----------

    def _get(self, kind: str) -> dict | None:
        return self.secrets.load().get(f"linkedin_{kind}")

    def status(self) -> dict:
        out = {}
        for kind in self.KINDS:
            c = self._get(kind)
            out[kind] = ({"connected": True, "saved": c.get("saved"), "name": c.get("name"),
                          "expires": c.get("expires")} if c else {"connected": False})
        return out

    def connect(self, kind: str, token: str) -> dict:
        """Check the token with a real call, then store it."""
        token = token.strip()
        if kind not in self.KINDS:
            raise ConnectorError(f"kind must be one of {self.KINDS}")
        if not token or any(c.isspace() for c in token):
            raise ConnectorError("paste the access token (one long line, no spaces)")
        now = time.time()
        entry = {"token": token, "saved": round(now),
                 "expires": round(now + 60 * 86400)}  # LinkedIn tokens last 60 days
        if kind == "post":
            status, _, body = self.http("GET", f"{API}/v2/userinfo",
                                        {"Authorization": f"Bearer {token}"}, None)
            if status != 200:
                raise ConnectorError("LinkedIn refused the token for posting ("
                                     f"{_error_text(status, body)}). Create it with the "
                                     "scopes openid, profile and w_member_social.")
            info = json.loads(body)
            entry.update(sub=info["sub"], name=info.get("name"))
        else:
            status, _, body = self._snapshot(token, "PROFILE", 0)
            if status != 200:
                hint = (" LinkedIn only offers this to members whose profile location is "
                        "in the EU/EEA or Switzerland." if status in (401, 403) else "")
                raise ConnectorError("LinkedIn refused the token for reading your profile "
                                     f"({_error_text(status, body)}).{hint}")
        self.secrets.put(f"linkedin_{kind}", entry)
        return self.status()[kind]

    def disconnect(self, kind: str) -> None:
        self.secrets.put(f"linkedin_{kind}", None)

    # -- tools (what agents get) -----------------------------------------------------

    def tool_specs(self) -> list[dict]:
        specs = []
        if self._get("profile"):
            specs.append({
                "name": "linkedin_profile",
                "description": "Read the user's own LinkedIn profile (connected by the "
                "user): headline, About, positions, education, skills and more. "
                "Read-only. LinkedIn has no way for apps to edit a profile: draft "
                "improvements for the user to paste in.",
                "strict": True,
                "input_schema": {"type": "object", "properties": {
                    "sections": {"type": "array", "items": {"type": "string",
                                                            "enum": PROFILE_DOMAINS},
                                 "description": "Which sections; [] for the usual ones"}},
                    "required": ["sections"], "additionalProperties": False}})
        if self._get("post"):
            specs.append({
                "name": "linkedin_post",
                "description": "Publish a post on the user's LinkedIn feed, publicly, as "
                "them: text, plus optional images from the workspace (JPG, PNG or GIF; 1 "
                "image, or 2 to 20 for a multi-image post). Make or find images first and "
                "save them in the workspace, and give each one alt text describing it. The "
                "user is shown the exact text and the images and must approve before "
                "anything is sent. Only when the task is to post.",
                "strict": True,
                "input_schema": {"type": "object", "properties": {
                    "text": {"type": "string"},
                    "images": {"type": "array", "description": "[] for a text-only post",
                               "items": {"type": "object", "properties": {
                                   "path": {"type": "string",
                                            "description": "workspace path of the image"},
                                   "alt_text": {"type": "string"}},
                                   "required": ["path", "alt_text"],
                                   "additionalProperties": False}}},
                    "required": ["text", "images"], "additionalProperties": False}})
        from . import recovery
        return recovery.declare_specs(specs, True)  # every connector tool is outside

    def describe(self) -> str:
        names = [t["name"] for t in self.tool_specs()]
        return ", ".join(names)

    def offer(self) -> str:
        """For agents: the LinkedIn access the user could turn on but hasn't."""
        missing = [k for k in self.KINDS if not self._get(k)]
        if not missing:
            return ""
        what = {"post": "post on the user's feed (each post needs the user's Publish click)",
                "profile": "read the user's own profile (EU/EEA/Swiss members only)"}
        return ("Not connected yet, but built in: LinkedIn, to "
                + " and to ".join(what[k] for k in missing) + ". The user turns it on in "
                "the dashboard: Settings, where they paste an access token from "
                "LinkedIn's Token Generator. It needs no client secret, no terminal and "
                "no script. If a goal needs LinkedIn, point the user there with those "
                "steps. Don't build your own LinkedIn client, and never ask the user to "
                "paste secrets into chat or a terminal.")

    def _snapshot(self, token: str, domain: str, start: int) -> tuple[int, dict, bytes]:
        q = urllib.parse.urlencode({"q": "criteria", "domain": domain, "start": start})
        return self.http("GET", f"{API}/rest/memberSnapshotData?{q}",
                         {"Authorization": f"Bearer {token}",
                          "Linkedin-Version": SNAPSHOT_VERSION}, None)

    def profile(self, sections: list[str]) -> str:
        c = self._get("profile")
        if not c:
            raise ConnectorError("LinkedIn profile access isn't connected")
        domains = [s for s in sections if s in PROFILE_DOMAINS] or PROFILE_DOMAINS[:5]
        out = []
        for domain in domains:
            rows = []
            for start in range(20):  # pages; LinkedIn ends with "No data found"
                status, _, body = self._snapshot(c["token"], domain, start)
                if status != 200:
                    if start == 0 and b"No data found" not in body:
                        rows.append(f"(couldn't read: {_error_text(status, body)})")
                    break
                data = json.loads(body)
                for el in data.get("elements", []):
                    for item in el.get("snapshotData", []):
                        rows.append("; ".join(f"{k}: {v}" for k, v in item.items()
                                              if v not in (None, "")))
                links = (data.get("paging") or {}).get("links") or []
                if not any(link.get("rel") == "next" for link in links):
                    break
            out.append(f"## {domain}\n" + ("\n".join(f"- {r}" for r in rows) or "(empty)"))
        text = "\n\n".join(out)
        return text[:MAX_PROFILE_CHARS] + ("\n[cut]" if len(text) > MAX_PROFILE_CHARS else "")

    def _versions(self):
        if self._posts_version:
            yield self._posts_version
        today = dt.date.today()
        for back in range(1, 13):  # LinkedIn supports roughly the last year of versions
            m = (today.year * 12 + today.month - 1) - back
            yield f"{m // 12}{m % 12 + 1:02d}"

    def _rest(self, method: str, path: str, token: str, body: bytes | None,
              ok: tuple[int, ...]) -> tuple[int, dict, bytes]:
        """A versioned REST call: tries recent API versions until one is served."""
        for version in self._versions():
            status, headers, resp = self.http(method, f"{API}{path}", {
                "Authorization": f"Bearer {token}", "Linkedin-Version": version,
                "X-Restli-Protocol-Version": "2.0.0", "Content-Type": "application/json"},
                body)
            if status == 426:  # this API version isn't served: try an older one
                continue
            if status in ok:
                self._posts_version = version
            return status, headers, resp
        raise ConnectorError("LinkedIn accepted none of the recent API versions")

    def upload_image(self, data: bytes) -> str:
        """Upload one image for the user's posts; returns its urn:li:image."""
        c = self._get("post")
        if not c:
            raise ConnectorError("LinkedIn posting isn't connected")
        if not image_kind(data):
            raise ConnectorError("LinkedIn takes JPG, PNG or GIF images")
        if len(data) > MAX_IMAGE_BYTES:
            raise ConnectorError(f"an image is over {MAX_IMAGE_BYTES // 2**20} MB")
        init = json.dumps({"initializeUploadRequest": {
            "owner": f"urn:li:person:{c['sub']}"}}).encode()
        status, _, resp = self._rest("POST", "/rest/images?action=initializeUpload",
                                     c["token"], init, ok=(200, 201))
        if status not in (200, 201):
            raise ConnectorError(f"LinkedIn didn't accept the image ({_error_text(status, resp)})")
        value = json.loads(resp).get("value", {})
        url, urn = value.get("uploadUrl"), value.get("image")
        if not url or not urn:
            raise ConnectorError("LinkedIn's image upload answer was missing its upload link")
        status, _, resp = self.http("PUT", url, {"Authorization": f"Bearer {c['token']}"}, data)
        if status not in (200, 201):
            raise ConnectorError(f"the image upload failed ({_error_text(status, resp)})")
        return urn

    def post(self, text: str, images: list[tuple[bytes, str]] | None = None) -> str:
        """Publish as the user: text, plus up to 20 (image bytes, alt text)."""
        c = self._get("post")
        if not c:
            raise ConnectorError("LinkedIn posting isn't connected")
        images = images or []
        if len(images) > MAX_IMAGES:
            raise ConnectorError(f"a post can have at most {MAX_IMAGES} images")
        media = []
        for data, alt in images:
            item = {"id": self.upload_image(data)}
            if alt.strip():
                item["altText"] = alt.strip()[:4086]
            media.append(item)
        body = {
            "author": f"urn:li:person:{c['sub']}", "commentary": text, "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                             "thirdPartyDistributionChannels": []},
            "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False}
        if len(media) == 1:
            body["content"] = {"media": media[0]}
        elif media:
            body["content"] = {"multiImage": {"images": media}}
        data = json.dumps(body).encode()
        # Uploaded images are processed asynchronously; a post that names one that
        # isn't ready yet can be refused, so retry a few times before giving up.
        for attempt in range(4 if media else 1):
            if attempt:
                self.sleep(3 * attempt)
            status, headers, resp = self._rest("POST", "/rest/posts", c["token"], data, ok=(201,))
            if status == 201:
                return headers.get("x-restli-id", "")
            if status in (401, 403):
                break
        raise ConnectorError(f"LinkedIn didn't publish the post ({_error_text(status, resp)})")


from . import recovery as _recovery

for _kind in LinkedIn.KINDS:  # every connector tool is an action outside the machine
    _recovery.declare(f"linkedin_{_kind}", True)
