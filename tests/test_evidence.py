# ruff: noqa: F811
"""WP-1: evidence block parser, hashing, deliverable check, and the kernel hook."""

from __future__ import annotations

import hashlib

import pytest

from agentic_os.evidence import deliverable_ok, parse_evidence, sha256_path
from tests.test_kernel import FakeClient, make_kernel, settings, text, tool  # noqa: F401

GOOD = ("Done.\n\n## Evidence\nDELIVERABLE: t/a.py\nCLAIM c1: works\n"
        "RAN c1: `python t/a.py` -> exit 0\nCLAIM c2: fast\nNOT VERIFIED c2: not timed\n")


def test_parse_valid():
    ev = parse_evidence(GOOD)
    assert ev.present and ev.valid and ev.error == ""
    assert ev.deliverable == "t/a.py"
    assert ev.claims == {"c1": "works", "c2": "fast"}
    assert ev.ran == [("c1", "python t/a.py", 0)]
    assert ev.not_verified == {"c2": "not timed"}


def test_parse_none_deliverable():
    assert parse_evidence("x\n## Evidence\nDELIVERABLE: none\nCLAIM c1: x\nNOT VERIFIED c1: y\n").valid


def test_missing():
    ev = parse_evidence("just a report")
    assert not ev.present and not ev.valid


@pytest.mark.parametrize("block", [
    "## Evidence\nDELIVERABLE: a\nRAN c9: `x` -> exit 0\n",  # unknown claim id
    "## Evidence\nDELIVERABLE: a\n## Evidence\nDELIVERABLE: b\n",  # second heading
    "## Evidence\nDELIVERABLE: /etc/passwd\n",
    "## Evidence\nDELIVERABLE: ../x\n",
    "## Evidence\nDELIVERABLE: a\n## Notes\nhi\n",  # not last section
    "## Evidence\nCLAIM c1: x\n",  # no deliverable line
    "## Evidence\nDELIVERABLE: a\nrandom prose\n",
])
def test_malformed(block):
    ev = parse_evidence(block)
    assert ev.present and not ev.valid and ev.error


def test_deliverable_ok(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "b.txt").write_text("y")
    assert deliverable_ok(tmp_path, "a.txt", {"a.txt"}, [])[0]
    assert deliverable_ok(tmp_path, "b.txt", set(), ["echo y > b.txt"])[0]
    ok, why = deliverable_ok(tmp_path, "b.txt", {"a.txt"}, [])
    assert not ok and "never wrote" in why
    assert not deliverable_ok(tmp_path, "nope.txt", {"nope.txt"}, [])[0]
    assert not deliverable_ok(tmp_path, "../x", set(), [])[0]


def test_sha256(tmp_path):
    (tmp_path / "f.txt").write_text("hello")
    assert sha256_path(tmp_path, "f.txt") == hashlib.sha256(b"hello").hexdigest()
    d = tmp_path / "d"
    d.mkdir()
    (d / "x").write_text("1")
    (d / "y").write_text("2")
    lines = f"x:{hashlib.sha256(b'1').hexdigest()}\ny:{hashlib.sha256(b'2').hexdigest()}"
    assert sha256_path(tmp_path, "d") == hashlib.sha256(lines.encode()).hexdigest()
    assert sha256_path(tmp_path, "missing") is None
    big = tmp_path / "big"
    big.mkdir()
    for i in range(501):
        (big / f"{i}.t").write_text("")
    assert sha256_path(tmp_path, "big") is None


def _blk(*lines, d="DELIVERABLE: none"):
    return "## Evidence\n" + d + "\n" + "\n".join(lines) + "\n"


@pytest.mark.parametrize("cmd", [
    "cat file.txt", "ls file.txt", "grep x file.txt", "head file.txt",
    "python x.py file.txt", "cat data.txt", "cp file.txt other.txt", "echo file.txt",
    "cat < file.txt", "cd sub && echo hi > other.txt",
])
def test_reads_do_not_count(tmp_path, cmd):
    (tmp_path / "file.txt").write_text("x")
    assert not deliverable_ok(tmp_path, "file.txt", set(), [cmd])[0]


def test_short_name_inside_other_command_fails(tmp_path):
    (tmp_path / "a").write_text("x")
    assert not deliverable_ok(tmp_path, "a", set(), ["cat data.txt"])[0]


@pytest.mark.parametrize("cmd", [
    "echo hi > file.txt", "echo hi >file.txt", "echo hi >> ./file.txt", "echo hi 1>file.txt",
    "cat x | tee file.txt", "cat x | tee -a file.txt", "cp x file.txt", "cp -f x ./file.txt",
    "mv x file.txt", "cd sub && echo hi > ../file.txt", "true; echo a > file.txt",
])
def test_writes_count(tmp_path, cmd):
    (tmp_path / "file.txt").write_text("x")
    (tmp_path / "sub").mkdir()
    assert deliverable_ok(tmp_path, "file.txt", set(), [cmd])[0]


def test_cd_prefix(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "o.txt").write_text("x")
    assert deliverable_ok(tmp_path, "sub/o.txt", set(), ["cd sub && echo 1 > o.txt"])[0]
    assert not deliverable_ok(tmp_path, "sub/o.txt", set(), ["echo 1 > o.txt"])[0]


@pytest.mark.parametrize("path", [".", "./", "", "  ", "a/./b", "a//b", "a/../b", "/x", "a b",
                                  "x" * 201, "a\x00b"])
def test_bad_paths_invalid(path, tmp_path):
    ev = parse_evidence(_blk("CLAIM c1: x", "NOT VERIFIED c1: y", d=f"DELIVERABLE: {path}"))
    assert not ev.valid
    assert not deliverable_ok(tmp_path, path, {path}, [f"echo > {path}"])[0]


def test_sha_symlink_not_followed(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    ws = tmp_path / "ws"
    d = ws / "d"
    d.mkdir(parents=True)
    (d / "x").write_text("1")
    plain = sha256_path(ws, "d")
    (d / "link").symlink_to(outside)
    (d / "dlink").symlink_to(tmp_path)
    assert sha256_path(ws, "d") == plain
    (ws / "top").symlink_to(outside)
    assert sha256_path(ws, "top") is None
    (ws / "tdir").symlink_to(d)
    assert sha256_path(ws, "tdir") is None
    assert sha256_path(ws, "tdir/x") is None
    assert not deliverable_ok(ws, "top", set(), ["echo > top"])[0]


def test_sha_cap_stops_early(tmp_path, monkeypatch):
    import agentic_os.evidence as e
    big = tmp_path / "big"
    big.mkdir()
    for i in range(10):
        (big / f"{i}.t").write_text("")
    monkeypatch.setattr(e, "MAX_HASH_FILES", 3)
    calls = []
    real = e._file_sha
    monkeypatch.setattr(e, "_file_sha", lambda f: calls.append(f) or real(f))
    assert sha256_path(tmp_path, "big") is None
    assert len(calls) <= 3


@pytest.mark.parametrize("lines", [
    ["CLAIM c1: x"],  # no RAN / NV
    ["CLAIM c1: x", "RAN c1: `a` -> exit 0", "NOT VERIFIED c1: y"],  # both
    ["CLAIM c1: x", "NOT VERIFIED c1: y", "NOT VERIFIED c1: z"],
    [],  # no claims
    ["CLAIM c1: " + "x" * 301, "NOT VERIFIED c1: y"],
    ["CLAIM c1: x", "RAN c1: `" + "a" * 301 + "` -> exit 0"],
    ["CLAIM c1: x", "RAN c1: `a`b` -> exit 0"],
])
def test_grammar_invalid(lines):
    ev = parse_evidence(_blk(*lines))
    assert not ev.valid and ev.error


def test_claim_limits():
    ok = [x for i in range(1, 13) for x in (f"CLAIM c{i}: x", f"NOT VERIFIED c{i}: y")]
    assert parse_evidence(_blk(*ok)).valid
    over = ok + ["CLAIM c13: x", "NOT VERIFIED c13: y"]
    ev = parse_evidence(_blk(*over))
    assert not ev.valid and "12" in ev.error
    assert parse_evidence(_blk("CLAIM c1: x", "RAN c1: `a` -> exit 0",
                               "RAN c1: `b` -> exit 1")).valid


APPROVE = {"decision": "approve", "summary": "ok", "required_changes": []}


def _run(settings, tmp_path, senior_script, evidence_check=True):
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [tool("delegate", task="write", tier="senior", review=True),
                                text("final")],
            "claude-sonnet-5-5": senior_script,
        },
        verdicts=[APPROVE] * 3)
    settings.review_final_answer = False
    settings.limits.evidence_check = evidence_check
    k = make_kernel(client, settings, tmp_path)
    k.run("go")
    senior = next(p for p in k.procs.values() if p.role == "senior")
    steps = sum(1 for m in senior.messages if m["role"] == "user"
                and "evidence block is not acceptable" in str(m["content"]))
    return k, senior, steps, client


def _write(path="a.txt"):
    return tool("write_file", path=path, content="hi")


def test_kernel_valid_block_no_fix(settings, tmp_path):
    rep = "ok\n\n## Evidence\nDELIVERABLE: a.txt\nCLAIM c1: wrote\nNOT VERIFIED c1: n/a\n"
    k, senior, steps, _ = _run(settings, tmp_path, [_write(), text(rep)])
    assert steps == 0  # no fix turn
    assert "evidence_block=valid" in senior.kernel_check
    assert senior.evidence_sha256 == hashlib.sha256(b"hi").hexdigest()
    assert "<kernel_check" in k.dossier(senior, rep)


def test_kernel_missing_block_one_fix(settings, tmp_path):
    good = "ok\n\n## Evidence\nDELIVERABLE: a.txt\nCLAIM c1: wrote\nRAN c1: `cat a.txt` -> exit 0\n"
    _k, senior, steps, _ = _run(settings, tmp_path, [_write(), text("no block"), text(good)])
    assert steps == 1
    assert "evidence_block=valid" in senior.kernel_check


def test_kernel_still_bad_after_fix_only_one_turn(settings, tmp_path):
    _k, senior, steps, _ = _run(settings, tmp_path,
                               [_write(), text("no block"), text("still none")])
    assert steps == 1
    assert "evidence_block=missing" in senior.kernel_check
    assert senior.status != "failed"


def test_kernel_evidence_check_off(settings, tmp_path):
    _k, senior, steps, _ = _run(settings, tmp_path, [_write(), text("no block")],
                               evidence_check=False)
    assert steps == 0
    assert senior.kernel_check == ""


def test_kernel_hostile_deliverable_path_never_crashes(settings, tmp_path):
    bad = "ok\n\n## Evidence\nDELIVERABLE: a\x00b\nCLAIM c1: x\n"
    _k, senior, steps, _ = _run(settings, tmp_path, [_write(), text(bad), text(bad)])
    assert steps == 1  # exactly one fix turn
    assert senior.status != "failed"
    assert "evidence_block=" in senior.kernel_check
