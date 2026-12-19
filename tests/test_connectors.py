"""LinkedIn connector against a fake LinkedIn: tokens stay out of agent context and
logs, and posting needs the user's approval."""

from __future__ import annotations

import json

import pytest
import os

from agentic_os.connectors import ConnectorError, LinkedIn, Secrets
from agentic_os.kernel import Kernel

from test_kernel import FakeClient, text, tool

TOKEN = "AQV-secret-token-123"


class FakeLinkedIn:
    def __init__(self, eea=True):
        self.eea, self.posts, self.calls, self.uploads = eea, [], [], []
        self.not_ready = 0

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers))
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 401, {}, b'{"message": "Invalid access token"}'
        if url.endswith("/v2/userinfo"):
            return 200, {}, json.dumps({"sub": "abc123", "name": "Sam Lee"}).encode()
        if "/rest/memberSnapshotData" in url:
            if not self.eea:
                return 403, {}, b'{"message": "Not enough permissions"}'
            assert headers["Linkedin-Version"] == "202312"
            if "domain=PROFILE" in url and "start=0" in url:
                return 200, {}, json.dumps({
                    "paging": {"links": [{"rel": "next", "href": "..."}]},
                    "elements": [{"snapshotDomain": "PROFILE", "snapshotData": [
                        {"First Name": "Sam", "Headline": "Engineer", "Summary": ""}]}]}).encode()
            if "domain=PROFILE" in url and "start=1" in url:
                return 200, {}, json.dumps({"elements": [{"snapshotData": [
                    {"Industry": "Software"}]}]}).encode()
            if "domain=POSITIONS" in url and "start=0" in url:
                return 200, {}, json.dumps({"elements": [{"snapshotData": [
                    {"Company Name": "Acme", "Title": "Dev"}]}]}).encode()
            return 404, {}, b'{"message": "No data found for this memberId"}'
        if url.endswith("/rest/images?action=initializeUpload"):
            if headers["Linkedin-Version"] > "202609":
                return 426, {}, b'{"message": "NONEXISTENT_VERSION"}'
            assert json.loads(body) == {"initializeUploadRequest": {"owner": "urn:li:person:abc123"}}
            n = len(self.uploads)
            self.uploads.append(None)
            return 200, {}, json.dumps({"value": {
                "uploadUrl": f"https://www.linkedin.com/dms-uploads/img{n}",
                "image": f"urn:li:image:img{n}", "uploadUrlExpiresAt": 1}}).encode()
        if "/dms-uploads/" in url:
            assert method == "PUT"
            self.uploads[int(url.rsplit("img", 1)[1])] = body
            return 201, {}, b""
        if url.endswith("/rest/posts"):
            if headers["Linkedin-Version"] > "202609":
                return 426, {}, b'{"message": "NONEXISTENT_VERSION"}'
            if self.not_ready:  # images still processing
                self.not_ready -= 1
                return 400, {}, b'{"message": "Image is not ready"}'
            self.posts.append(json.loads(body))
            return 201, {"x-restli-id": "urn:li:share:42"}, b""
        return 404, {}, b"{}"


def connected(tmp_path, fake):
    li = LinkedIn(Secrets(tmp_path / "connections.json"), http=fake)
    li.connect("profile", TOKEN)
    li.connect("post", TOKEN)
    return li


def test_connect_checks_tokens_and_stores_them_privately(tmp_path):
    fake = FakeLinkedIn()
    li = LinkedIn(Secrets(tmp_path / "c.json"), http=fake)
    try:
        li.connect("post", "wrong")
        raise AssertionError("should refuse")
    except Exception as e:
        assert "refused the token" in str(e)
    assert li.connect("post", TOKEN)["name"] == "Sam Lee"
    assert oct(os.stat(tmp_path / "c.json").st_mode & 0o777) == "0o600"
    assert TOKEN not in json.dumps(li.status())  # status never returns the token
    outside = LinkedIn(Secrets(tmp_path / "d.json"), http=FakeLinkedIn(eea=False))
    try:
        outside.connect("profile", TOKEN)
        raise AssertionError("should refuse")
    except Exception as e:
        assert "EU/EEA or Switzerland" in str(e)


def test_profile_pages_and_formats(tmp_path):
    li = connected(tmp_path, FakeLinkedIn())
    out = li.profile(["PROFILE", "POSITIONS"])
    assert "## PROFILE\n- First Name: Sam; Headline: Engineer\n- Industry: Software" in out
    assert "## POSITIONS\n- Company Name: Acme; Title: Dev" in out


def kernel_with(tmp_path, li, script, answer):
    from agentic_os.config import Settings
    s = Settings(workspace=str(tmp_path / "ws"))
    s.review_final_answer = False
    client = FakeClient({"claude-opus-5-5": [
        tool("delegate", task="post it", tier="junior", review=False), text("done")],
        "claude-haiku-5-5": script}, [])
    asked = []
    k = Kernel(client, s, state_dir=str(tmp_path / ".aos"), connectors=li,
               ask=lambda pid, q, items: asked.append(items) or answer)
    return k, asked


def test_post_needs_the_users_approval(tmp_path):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    k, asked = kernel_with(tmp_path, li, [tool("linkedin_post", text="Hello network"),
                                          text("posted")], "Publish")
    k.run("post hello")
    assert asked[0][0]["options"] == ["Publish", "Don't publish"]
    assert "Hello network" in asked[0][0]["question"]
    post = fake.posts[0]
    assert post["author"] == "urn:li:person:abc123" and post["commentary"] == "Hello network"
    j1 = k.procs["j1"]
    assert "Published on LinkedIn (urn:li:share:42)" in str(j1.messages)
    # An older API version was found after 426s, and the token never reached the
    # agent's conversation or the audit log.
    assert TOKEN not in str(j1.messages)
    assert TOKEN not in (tmp_path / ".aos" / "audit.jsonl").read_text()


def test_declined_post_is_not_sent(tmp_path):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    k, _ = kernel_with(tmp_path, li, [tool("linkedin_post", text="Hi"), text("ok")],
                       "Don't publish")
    k.run("post hi")
    assert fake.posts == []
    assert "Not published: the user didn't approve" in str(k.procs["j1"].messages)


def test_tools_only_when_connected(tmp_path):
    li = LinkedIn(Secrets(tmp_path / "none.json"), http=FakeLinkedIn())
    assert li.tool_specs() == []
    li.connect("profile", TOKEN)
    assert [t["name"] for t in li.tool_specs()] == ["linkedin_profile"]


def test_manager_is_told_how_to_connect_what_is_missing(tmp_path):
    # Without this the agents built their own LinkedIn client and asked the user to
    # type the app's client secret into a terminal.
    from agentic_os.config import Settings
    li = LinkedIn(Secrets(tmp_path / "c.json"), http=FakeLinkedIn())
    k = Kernel(FakeClient({}, []), Settings(workspace=str(tmp_path / "ws")),
               state_dir=str(tmp_path / ".aos"), connectors=li)
    m = k.spawn("manager", "g", None)
    s = k.spawn("senior", "t", m)
    prompt = k.system_prompt(m)
    assert "Settings" in prompt and "Token Generator" in prompt
    assert "no client secret" in prompt and "post on the user's feed" in prompt
    assert "Token Generator" not in k.system_prompt(s)
    li.connect("post", TOKEN)
    assert "post on the user's feed" not in k.system_prompt(m)
    li.connect("profile", TOKEN)
    assert "Token Generator" not in k.system_prompt(m)


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40
JPG = b"\xff\xd8\xff" + b"1" * 40


def test_post_with_images(tmp_path):
    fake = FakeLinkedIn()
    li = LinkedIn(Secrets(tmp_path / "c.json"), http=fake, sleep=lambda s: None)
    li.connect("post", TOKEN)
    # One image: content.media, with alt text.
    li.post("One", [(PNG, "a chart")])
    assert fake.uploads == [PNG]
    assert fake.posts[-1]["content"] == {"media": {"id": "urn:li:image:img0", "altText": "a chart"}}
    # Several: content.multiImage; a post refused while images process is retried.
    fake.not_ready = 2
    li.post("Two", [(PNG, "first"), (JPG, "")])
    assert fake.posts[-1]["content"] == {"multiImage": {"images": [
        {"id": "urn:li:image:img1", "altText": "first"}, {"id": "urn:li:image:img2"}]}}
    assert "content" not in li.post("Text only") and "content" not in fake.posts[-1]
    with pytest.raises(ConnectorError):
        li.post("bad", [(b"%PDF-1.4", "")])
    with pytest.raises(ConnectorError):
        li.post("many", [(PNG, "")] * 21)


def test_kernel_shows_images_before_posting(tmp_path):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    li.sleep = lambda s: None
    ws = tmp_path / "ws"
    (ws / "img").mkdir(parents=True)
    (ws / "img" / "chart.png").write_bytes(PNG)
    (ws / "notes.txt").write_text("not an image")
    k, asked = kernel_with(tmp_path, li, [
        tool("linkedin_post", text="Look", images=[{"path": "notes.txt", "alt_text": ""}]),
        tool("linkedin_post", text="Look", images=[{"path": "/workspace/img/chart.png",
                                                    "alt_text": "sales chart"}]),
        text("posted")], "Publish")
    k.run("post with a chart")
    msgs = str(k.procs["j1"].messages)
    assert "isn't a JPG, PNG or GIF" in msgs
    assert len(asked) == 1 and asked[0][0]["images"] == ["img/chart.png"]
    assert "With 1 image: img/chart.png" in asked[0][0]["question"]
    assert fake.posts[0]["content"]["media"]["altText"] == "sales chart"
    assert "with 1 image(s)" in msgs
