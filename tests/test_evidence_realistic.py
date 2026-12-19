"""Real-world shapes of the Evidence block that were wrongly rejected (each one caused a
needless evidence_fix_turn), plus checks that the strictness is unchanged."""
import pytest

from agentic_os.evidence import deliverable_ok, parse_evidence

H = "## Evidence\n"
BODY = "DELIVERABLE: a/b.md\nCLAIM c1: exists\nRAN c1: `ls -l /workspace/a/b.md` -> exit 0\n"


def ok(text):
    ev = parse_evidence(text)
    assert ev.valid, ev.error
    return ev


def test_plain_block_valid_and_trailing_blank_lines():
    assert ok(H + BODY + "\n\n").deliverable == "a/b.md"


def test_absolute_workspace_path():
    assert ok(H + BODY.replace("a/b.md\nCLAIM", "/workspace/a/b.md\nCLAIM", 1)).deliverable == "a/b.md"


def test_absolute_path_outside_workspace_still_rejected():
    ev = parse_evidence(H + BODY.replace("DELIVERABLE: a/b.md", "DELIVERABLE: /etc/passwd"))
    assert not ev.valid


@pytest.mark.parametrize("path", ["../x.md", "/workspace/../x.md", "/workspace/", "~/x"])
def test_bad_paths_still_rejected(path):
    assert not parse_evidence(H + BODY.replace("a/b.md\nCLAIM", path + "\nCLAIM", 1)).valid


def test_bold_labels():
    ev = ok(H + "**DELIVERABLE:** a/b.md\n**CLAIM c1:** e\n**RAN c1:** `ls` -> exit 0\n")
    assert ev.ran == [("c1", "ls", 0)]


def test_bullets():
    ok(H + "- DELIVERABLE: a/b.md\n- CLAIM c1: e\n* RAN c1: `ls` -> exit 0\n")


def test_code_fence():
    ok(H + "```\n" + BODY + "```\n")
    ok(H + "```text\n" + BODY + "```")


def test_backticked_path():
    assert ok(H + BODY.replace("a/b.md\nCLAIM", "`a/b.md`\nCLAIM", 1)).deliverable == "a/b.md"


def test_crlf():
    assert ok((H + BODY).replace("\n", "\r\n")).deliverable == "a/b.md"


def test_arrow_and_exit_colon():
    ok(H + "DELIVERABLE: none\nCLAIM c1: e\nRAN c1: `ls` → exit 0\n")
    ok(H + "DELIVERABLE: none\nCLAIM c1: e\nRAN c1: `ls` -> exit: 2\n")


def test_not_verified_without_claim_line():
    # The kernel's own fix prompt shows "NOT VERIFIED c2" with no CLAIM c2.
    ev = ok(H + BODY + "NOT VERIFIED c2: no browser\n")
    assert ev.not_verified["c2"] == "no browser"


def test_still_strict():
    assert not parse_evidence("no block at all").present
    assert not parse_evidence(H + "DELIVERABLE: none\nCLAIM c1: e\n").valid  # no RAN / NV
    assert not parse_evidence(H + "DELIVERABLE: none\nCLAIM c1: e\nRAN c1: ls -> exit 0\n").valid
    assert not parse_evidence(H + "DELIVERABLE: none\nCLAIM c1: e\nRAN c1: `ls`\n").valid
    assert not parse_evidence(H + "DELIVERABLE: none\nCLAIM c9: e\nRAN c1: `ls` -> exit 0\n").valid
    assert not parse_evidence(H + BODY + "Done.\n").valid  # prose after the block
    assert not parse_evidence(H + BODY + "## Next\n").valid
    assert not parse_evidence(H + BODY + H + BODY).valid  # two headings


def test_deliverable_written_by_write_file_or_shell(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b.md").write_text("x")
    rel = ok(H + BODY.replace("a/b.md\nCLAIM", "/workspace/a/b.md\nCLAIM", 1)).deliverable
    assert deliverable_ok(tmp_path, rel, {"a/b.md"}, [])[0]
    assert deliverable_ok(tmp_path, rel, set(), ["echo hi > a/b.md"])[0]
    assert deliverable_ok(tmp_path, rel, set(), ["cd a && cat x | tee b.md"])[0]
    assert not deliverable_ok(tmp_path, rel, set(), ["ls a"])[0]  # exists, never written
    assert not deliverable_ok(tmp_path, "a/none.md", {"a/none.md"}, [])[0]  # does not exist


def test_heredoc_with_apostrophe_counts_as_write(tmp_path):
    """Root cause of a real invalid block: `cat > f <<'EOF'` whose body had an apostrophe
    broke the lexer, so the written deliverable looked 'never written'."""
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "R.md").write_text("x")
    cmd = ("mkdir -p /workspace/t && cat > t/R.md <<'EOF'\nit can't parse\nEOF\n"
           "cd /workspace && ls -l t")
    assert deliverable_ok(tmp_path, "t/R.md", set(), [cmd])[0]
    cmd2 = "cat <<EOF > t/R.md\nwon't\nEOF"
    assert deliverable_ok(tmp_path, "t/R.md", set(), [cmd2])[0]
    # a heredoc that only reads does not make a write
    assert not deliverable_ok(tmp_path, "t/R.md", set(), ["cat <<'EOF' | wc -l\ncan't\nEOF"])[0]


def test_flattened_block_is_not_parsed():
    flat = (H + BODY).replace("\n", " ")
    assert not parse_evidence(flat).present  # only a real line-start heading counts


# --- real write_file shape: Kernel.sys_write_file stores str(path.relative_to(root)) ---
TASK_BLOCK = (
    "## Evidence\n"
    "DELIVERABLE: self_improvement/upgrade_20261212/AUDIT_FINDINGS.md\n"
    "CLAIM c1: the deliverable exists\n"
    "RAN c1: `ls -l /workspace/self_improvement/upgrade_20261212/AUDIT_FINDINGS.md` -> exit 0\n"
    "RAN c1: `sha256sum /workspace/self_improvement/upgrade_20261212/AUDIT_FINDINGS.md` -> exit 0\n"
)
REL = "self_improvement/upgrade_20261212/AUDIT_FINDINGS.md"


def _mk(tmp_path):
    f = tmp_path / REL
    f.parent.mkdir(parents=True)
    f.write_text("x")


def test_task_block_valid_and_written_by_write_file(tmp_path):
    _mk(tmp_path)
    ev = ok(TASK_BLOCK)
    assert deliverable_ok(tmp_path, ev.deliverable, {REL}, [])[0]
    ev_abs = ok(TASK_BLOCK.replace("DELIVERABLE: ", "DELIVERABLE: /workspace/", 1))
    assert deliverable_ok(tmp_path, ev_abs.deliverable, {REL}, [])[0]


def test_task_block_written_by_run_shell(tmp_path):
    _mk(tmp_path)
    ev = ok(TASK_BLOCK)
    cmd = f"cat > {tmp_path}/{REL} <<'EOF'\nit's text\nEOF"
    assert deliverable_ok(tmp_path, ev.deliverable, set(), [cmd])[0]
    assert not deliverable_ok(tmp_path, ev.deliverable, set(), [f"ls -l {tmp_path}/{REL}"])[0]


# --- heredoc stripping must never invent a write ---
def _w(tmp_path, cmd, rel="other.md"):
    (tmp_path / rel).write_text("x")
    return deliverable_ok(tmp_path, rel, set(), [cmd])[0]


def test_heredoc_body_paths_not_counted(tmp_path):
    assert not _w(tmp_path, "cat <<'EOF'\necho hi > other.md\ncp a other.md\nEOF")
    assert not _w(tmp_path, "cat <<EOF\necho hi > other.md\nEOF")
    assert not _w(tmp_path, "cat <<-EOF\n\techo hi > other.md\n\tEOF")
    assert not _w(tmp_path, 'cat <<"EOF"\ntee other.md\nEOF')


def test_two_heredocs_and_real_target(tmp_path):
    cmd = "cat <<A > real.md\necho x > other.md\nA\ncat <<'B'\ntee other.md\nB"
    (tmp_path / "real.md").write_text("x")
    assert deliverable_ok(tmp_path, "real.md", set(), [cmd])[0]
    (tmp_path / "other.md").write_text("x")
    assert not deliverable_ok(tmp_path, "other.md", set(), [cmd])[0]


def test_here_string_is_not_heredoc(tmp_path):
    # `<<<` must not swallow following lines: the write after it still counts, and the
    # lines are not skipped looking for a delimiter.
    assert _w(tmp_path, "cat <<< hi\necho y > other.md")
    assert not _w(tmp_path, "cat <<< EOF\necho y")


def test_kernel_templates_show_a_claim_for_every_not_verified():
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("agentic_os", "kernel.py").read_text()
    for m in re.finditer(r"NOT VERIFIED (c\d+): <", src):
        assert f"CLAIM {m.group(1)}:" in src[max(0, m.start() - 400):m.start()]
