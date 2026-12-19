"""Cost estimate: both figures logged, budget uses the higher one."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from agentic_os.config import TIERS
from agentic_os.llm import Backend


class _Audit:
    def __init__(self):
        self.events = []

    def log(self, name, **k):
        self.events.append((name, k))


def test_token_cost_matches_list_prices_sonnet():
    u = {"input_tokens": 0, "output_tokens": 134_000,
         "cache_read_input_tokens": 7_000_000, "cache_creation_input_tokens": 360_000}
    # 0.36M*2.5 + 7.0M*0.20 (cache read = 0.1 x $2 input) + 0.134M*10 = 0.9 + 1.4 + 1.34
    assert Backend.token_cost_usd(TIERS["senior"], u) == pytest.approx(3.64, abs=0.01)


def test_one_hour_cache_writes_cost_double():
    u = {"cache_creation_input_tokens": 1_000_000,
         "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    assert Backend.token_cost_usd(TIERS["senior"], u) == pytest.approx(4.0)
    assert Backend.token_cost_usd(TIERS["senior"], {"cache_creation_input_tokens": 1_000_000}) \
        == pytest.approx(2.5)


def test_unknown_tier_or_usage_is_zero():
    assert Backend.token_cost_usd(None, {"input_tokens": 5}) == 0.0
    assert Backend.token_cost_usd(TIERS["senior"], None) == 0.0


def _backend(monkeypatch):
    from tests.test_turn_allowance_event import _stub_sdk
    sub = _stub_sdk(monkeypatch)
    a = _Audit()
    return sub.SubscriptionBackend(5.0, a), a


def _res(cost, usage):
    return NS(total_cost_usd=cost, subtype="success", num_turns=1, is_error=False, usage=usage)


def test_budget_uses_higher_figure_and_logs_both(monkeypatch):
    b, a = _backend(monkeypatch)
    b.note_role("s1", "senior")
    b._record("s1", _res(0.50, {"input_tokens": 1000, "output_tokens": 100}), "llm_session")
    ev = a.events[0][1]
    assert ev["sdk_cost_usd"] == 0.5 and ev["token_cost_usd"] < 0.01
    assert ev["cost_usd"] == 0.5 and b.spent_usd == pytest.approx(0.5)
    # token figure higher than SDK figure: budget takes the token figure (never lower)
    b._record("s1", _res(0.0, {"output_tokens": 1_000_000}), "llm_session")
    assert a.events[1][1]["cost_usd"] == pytest.approx(10.0)
    assert b.spent_usd == pytest.approx(10.5)


def test_council_call_uses_tier_hint(monkeypatch):
    b, a = _backend(monkeypatch)
    b._tier_hint = {"g:red": "manager"}
    b._record("g:red", _res(0.0, {"output_tokens": 1_000_000}), "llm_call",
              tier_name=b._tier_hint["g:red"])
    assert a.events[0][1]["token_cost_usd"] == pytest.approx(20.0)
