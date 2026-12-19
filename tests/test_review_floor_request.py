# ruff: noqa: F811
"""request_review applies the same kernel floor as run_with_review, and logs it."""
from __future__ import annotations

import pytest

from tests.test_kernel import settings  # noqa: F401
from tests.test_review_floor_extra import _count
from tests.test_review_levels import kern, proc


def _blob(tmp_path):
    return "".join(p.read_text() for p in (tmp_path / ".aos").rglob("*.jsonl"))


@pytest.mark.parametrize("level", ["auto", "light"])
def test_floor_raises_to_full_for_each_touch(settings, tmp_path, level):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.sys_request_review(proc(k, "senior", files=["agentic-os/agentic_os/x.py"]), "t", "w", level)
    k.sys_request_review(proc(k, "senior", files=["out/report.md"]), "t", "w", level)
    k.external_calls.add("linkedin_post")
    k.sys_request_review(proc(k, "senior"), "t", "w", level)
    assert calls == ["full"] * 3


def test_plain_work_stays_light_and_full_is_never_lowered(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.sys_request_review(proc(k, "senior"), "t", "w", "auto")
    k.sys_request_review(proc(k, "senior"), "t", "w", "full")
    k.sys_request_review(proc(k, "senior", files=["out/a.md"]), "t", "w", "full")
    assert calls == ["light", "full", "full"]


def test_floor_event_logged_on_auto_raise(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    _count(k)
    k.sys_request_review(proc(k, "senior", files=["out/report.md"]), "t", "w")
    blob = _blob(tmp_path)
    assert '"review_level_floor_applied"' in blob and '"asked": "auto"' in blob


def test_floor_event_not_logged_without_floor(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    _count(k)
    k.sys_request_review(proc(k, "senior"), "t", "w")
    assert "review_level_floor_applied" not in _blob(tmp_path)


def test_run_with_review_logs_floor_on_auto(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "senior", files=["out/report.md"])
    assert k.review_level(p, "auto") == "full"
    assert '"review_level_floor_applied"' in _blob(tmp_path)
