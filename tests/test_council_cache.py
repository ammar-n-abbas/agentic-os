"""The council shares one cached prefix: same system prompt, dossier first, hat text after."""
import threading

from agentic_os import council as cm
from agentic_os.config import HATS
from agentic_os.council import COUNCIL_SYSTEM, Council, _hat_system


class FakeLLM:
    def __init__(self, name="base", decision="approve", scores=None):
        self.name = name
        self.calls = []
        self.lock = threading.Lock()
        self.decision = decision
        self.scores = scores or {}

    def structured(self, *, pid, tier_name, system, prompt, output_format, max_tokens=4000):
        with self.lock:
            self.calls.append((pid.split(":")[-1], system, prompt))
        props = output_format["schema"]["properties"] if "schema" in output_format else {}
        if "decision" in props:
            return {"decision": self.decision, "summary": "s", "required_changes": ["x"]
                    if self.decision != "approve" else []}
        return {"score": self.scores.get(pid.split(":")[-1], 7), "observations": ["o"],
                "must_fix": []}


def text(prompt):
    return prompt if isinstance(prompt, str) else "".join(b["text"] for b in prompt)


def dossier_of(task="T", work="W"):
    return f"<task>\n{task}\n</task>\n\n<work>\n{work}\n</work>"


def test_identical_system_and_dossier_prefix():
    b = FakeLLM()
    Council(b, HATS).review("p", "T", "W")
    assert len(b.calls) == len(HATS) + 1
    assert {c[1] for c in b.calls} == {COUNCIL_SYSTEM}
    d = dossier_of()
    for hat, _, prompt in b.calls:
        assert text(prompt).startswith(d), hat
        assert prompt != d  # something follows the dossier


def test_hat_text_after_dossier_and_no_hat_name_in_shared_part():
    b = FakeLLM()
    Council(b, HATS).review("p", "T", "W")
    d = dossier_of()
    for h in HATS:
        prompt = text(next(c[2] for c in b.calls if c[0] == h.color))
        tail = prompt[len(d):]
        assert _hat_system(h) in tail and h.lens in tail
    assert h.color.upper() not in COUNCIL_SYSTEM


def test_blue_and_light_share_the_dossier_prefix():
    b = FakeLLM()
    c = Council(b, HATS)
    c.review("p", "T", "W")
    c.review_light("p", "T", "W")
    d = dossier_of()
    blue = text(next(x[2] for x in b.calls if x[0] == "blue"))
    light = text(next(x[2] for x in b.calls if x[0] == "light"))
    assert blue.startswith(d) and light.startswith(d)
    assert "<council>" in blue.split(d, 1)[1] and cm.BLUE_SYSTEM in blue
    assert {x[1] for x in b.calls} == {COUNCIL_SYSTEM}


def test_api_backend_gets_cache_breakpoint_at_dossier_end():
    b = FakeLLM(name="api")
    Council(b, HATS).review("p", "T", "W")
    d = dossier_of()
    for hat, _, prompt in b.calls:
        assert isinstance(prompt, list)
        assert prompt[0] == {"type": "text", "text": d, "cache_control": {"type": "ephemeral"}}
        assert "cache_control" not in prompt[1]
    assert len({c[2][0]["text"] for c in b.calls}) == 1  # byte-identical shared block


def test_first_hat_called_before_the_others():
    order = []

    class B(FakeLLM):
        def structured(self, **kw):
            hat = kw["pid"].split(":")[-1]
            order.append(("start", hat))
            if hat == HATS[0].color:
                assert len(order) == 1
            r = super().structured(**kw)
            order.append(("end", hat))
            return r

    Council(B(), HATS).review("p", "T", "W")
    assert order[0] == ("start", HATS[0].color) and order[1] == ("end", HATS[0].color)
    assert order.index(("start", "blue")) > max(order.index(("end", h.color)) for h in HATS)


def test_verdict_logic_unchanged():
    for dec in ("approve", "revise", "reject"):
        v = Council(FakeLLM(decision=dec), HATS).review("p", "T", "W")
        assert v.decision == dec
        assert [c.hat for c in v.critiques] == [h.color for h in HATS]
        assert all(c.score == 7 for c in v.critiques)

    class Bad(FakeLLM):
        def structured(self, **kw):
            if kw["pid"].endswith(":black"):
                raise ValueError("bad")
            return super().structured(**kw)
    v = Council(Bad(), HATS).review("p", "T", "W")
    assert [c.hat for c in v.critiques] == [h.color for h in HATS if h.color != "black"]
    light = Council(FakeLLM(decision="revise"), HATS).review_light("p", "T", "W")
    assert light.decision == "revise" and light.critiques == []


def test_hat_name_is_in_the_logged_pid():
    b = FakeLLM()
    Council(b, HATS).review("g7", "T", "W")
    # llm_call logs pid (g7:<hat>) next to cache_creation/cache_read tokens
    assert {c[0] for c in b.calls} == {h.color for h in HATS} | {"blue"}


# ---- white hat (the cache-warming first call) fails: handled like any failed hat ----
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402
import importlib.machinery  # noqa: E402
import importlib.util  # noqa: E402


class WhiteFails(FakeLLM):
    def __init__(self, exc, **kw):
        super().__init__(**kw)
        self.exc = exc

    def structured(self, *, pid, **kw):
        if pid.endswith(":white"):
            raise self.exc
        return super().structured(pid=pid, **kw)


def test_white_failure_others_and_blue_still_run_and_note_names_white():
    from agentic_os.council import StructuredOutputError
    for exc in (StructuredOutputError("bad"), RuntimeError("sdk session failed")):
        b = WhiteFails(exc)
        v = Council(b, HATS).review("p", "T", "W")
        ran = [c[0] for c in b.calls]
        assert set(ran) == {h.color for h in HATS if h.color != "white"} | {"blue"}
        assert v.decision == "approve"
        assert {c.hat for c in v.critiques} == set(ran) - {"blue"}
        blue_prompt = text(next(c[2] for c in b.calls if c[0] == "blue"))
        assert "These hats gave no usable answer: white. Do not approve on silence." in blue_prompt


def test_white_failure_matches_old_all_parallel_result():
    """Old code ran every hat in parallel and dropped a failed one; a failed white must give the same verdict."""
    from agentic_os.council import StructuredOutputError
    new = Council(WhiteFails(StructuredOutputError("x"), decision="revise"), HATS).review("p", "T", "W")
    assert new.decision == "revise" and new.required_changes == ["x"]
    assert [c.hat for c in new.critiques] == [h.color for h in HATS if h.color != "white"]


def test_all_hats_failing_is_still_the_no_verdict_reject():
    from agentic_os.council import StructuredOutputError

    class AllFail(FakeLLM):
        def structured(self, **kw):
            raise StructuredOutputError("x")
    c = Council(AllFail(), HATS)
    v1 = c.review("p", "T", "W")  # first empty review is a revise, never an approval
    v2 = c.review("p", "T", "W")  # the second in a row is a reject (unchanged rule)
    assert (v1.decision, v2.decision) == ("revise", "reject")


def test_run_halted_from_white_still_propagates():
    import pytest
    from agentic_os.council import RunHalted
    with pytest.raises(RunHalted):
        Council(WhiteFails(RunHalted("stop")), HATS).review("p", "T", "W")


# ---- hat text and schemas are byte-identical to the pre-upgrade council.py ----
OLD = Path(__file__).resolve().parent / "fixtures" / "council_pre_cache.py.txt"  # copy of the pre-upgrade council.py


def test_hat_text_and_schemas_identical_to_old_except_work_above():
    import pytest
    if not OLD.exists():
        pytest.skip("pre-upgrade council.py copy not present")
    spec = importlib.util.spec_from_file_location("agentic_os.old_council", OLD, loader=importlib.machinery.SourceFileLoader("agentic_os.old_council", str(OLD)))
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    assert old.CRITIQUE_FORMAT == cm.CRITIQUE_FORMAT
    assert old.VERDICT_FORMAT == cm.VERDICT_FORMAT
    assert old.BLUE_SYSTEM == cm.BLUE_SYSTEM and old.LIGHT_SYSTEM == cm.LIGHT_SYSTEM
    assert old.EVIDENCE_RULE == cm.EVIDENCE_RULE and old.EVIDENCE_NOT_EXPECTED == cm.EVIDENCE_NOT_EXPECTED
    for h in HATS:
        for exp in (True, False):
            assert old._hat_system(h, exp).replace("work below", "work above") == cm._hat_system(h, exp)
