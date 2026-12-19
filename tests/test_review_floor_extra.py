# ruff: noqa: F811
"""Review-level floor edge cases not covered by tests/test_review_levels.py."""
from __future__ import annotations

from typing import ClassVar

from tests.test_kernel import settings  # noqa: F401
from tests.test_review_levels import kern, proc


def test_missing_shell_cmds_is_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k); p.shell_cmds = None
    assert k.review_level(p) == "full"


def test_children_none_final_manager_is_light_not_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "manager"); p.children = None
    # finding: `not proc.children` treats None as "no children" (kernel.py:1235); real Process
    # always has a list, so this is theoretical.
    assert k.review_level(p, final=True) == "light"


def test_unrecognised_external_tool_name_triggers_floor(settings, tmp_path):
    """Fail-closed: syscall() records every tool that is not a known internal one."""
    k, _ = kern(settings, tmp_path)
    for name in ("slack_message", "linkedin_comment", "browser_click"):
        k.external_calls = set()
        p = proc(k)
        k.syscall(p, name, {})
        assert k.external_calls == {name}
        assert k.review_level(p) == "full"


def test_internal_tool_does_not_trigger_floor(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k)
    k.syscall(p, "read_messages", {"wait_seconds": 0})
    assert k.external_calls == set() and k.review_level(p) == "skip"


def test_denied_call_with_external_prefix_is_still_recorded(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k)
    out, err = k.syscall(p, "send_email", {})
    assert err and "permission denied" in out
    assert k.external_calls == {"send_email"}  # recorded before the permission check
    assert k.review_level(p) == "full"


def test_external_floor_beats_manager_light_and_skip(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    k.external_calls.add("linkedin_post")
    for ask in ("light", "skip", "auto", "bogus", None):
        assert k.review_level(proc(k), ask) == "full"


def _count(k):
    calls = []
    k.council.review_light = lambda *a, **kw: calls.append("light") or _V()
    k.council.review = lambda *a, **kw: calls.append("full") or _V()
    return calls


def test_request_review_no_floor_is_light_unless_asked_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.sys_request_review(proc(k, "senior"), "t", "w")
    k.sys_request_review(proc(k, "senior"), "t", "w", review_level="full")
    assert calls == ["light", "full"]


def test_request_review_after_external_call_is_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.external_calls.add("linkedin_post")
    k.sys_request_review(proc(k, "senior"), "t", "w", review_level="light")
    k.syscall(proc(k, "senior"), "slack_message", {})
    k.sys_request_review(proc(k, "senior"), "t", "w")
    assert calls == ["full", "full"]


def test_request_review_agentic_os_file_is_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.sys_request_review(proc(k, "senior", files=["agentic-os/agentic_os/x.py"]), "t", "w")
    k.sys_request_review(proc(k, "senior", files=["out/report.md"]), "t", "w")
    k.sys_request_review(proc(k, "senior", files=[".scratch/a"]), "t", "w")
    assert calls == ["full", "full", "light"]


def test_request_review_classifier_error_and_switch_off_are_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k._review_floor = lambda *a, **kw: 1 / 0
    k.sys_request_review(proc(k, "senior"), "t", "w")
    del k._review_floor
    k.limits.light_review = False
    k.sys_request_review(proc(k, "senior"), "t", "w")
    assert calls == ["full", "full"]


class _V:
    decision, summary = "approve", "ok"
    required_changes: ClassVar[list] = []
    critiques: ClassVar[list] = []

    def model_dump_json(self, indent=2):
        return "{}"
