"""OpenAI backend (--backend openai): offline, with a scripted fake Responses client."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("openai")  # optional: pip install 'agentic-os[openai]'

from agentic_os.audit import AuditLog
from agentic_os.config import OPENAI_TIERS, Settings
from agentic_os.kernel import Kernel
from agentic_os.llm import BudgetExceeded
from agentic_os.openai_backend import (OpenAIBackend, as_input_item, function_output,
                                       function_tools, strict_ok, text_format)

MANAGER, JUNIOR = OPENAI_TIERS["manager"].model, OPENAI_TIERS["junior"].model


def usage(inp=1000, out=200, cached=0):
    return NS(input_tokens=inp, output_tokens=out,
              input_tokens_details=NS(cached_tokens=cached, cache_write_tokens=0),
              output_tokens_details=NS(reasoning_tokens=50))


def resp(*items, status="completed", reason=None, model="m"):
    return NS(output=list(items), status=status, model=model, usage=usage(),
              incomplete_details=NS(reason=reason) if reason else None, error=None)


def reasoning(n=0):
    return NS(type="reasoning", id=f"rs_{n}", summary=[], encrypted_content=f"enc{n}")


def msg(text):
    return NS(type="message", id="msg", role="assistant", status="completed",
              content=[NS(type="output_text", text=text, annotations=[])])


def call(name, n=0, **args):
    return NS(type="function_call", id=f"fc_{n}", call_id=f"call_{name}_{n}", name=name,
              arguments=json.dumps(args), status="completed")


def text(t):
    return resp(reasoning(), msg(t))


def tool(name, n=0, **args):
    return resp(reasoning(n), call(name, n, **args))


class FakeOpenAI:
    """Scripted per model; council calls are recognised by their text.format schema."""

    def __init__(self, scripts, verdicts):
        self.scripts = {m: list(s) for m, s in scripts.items()}
        self.verdicts = list(verdicts)
        self.calls = []
        self.responses = NS(create=self.create)

    def create(self, **kw):
        # Copy the input list: the backend keeps appending to the same list object.
        self.calls.append({**kw, "input": list(kw["input"])})
        fmt = (kw.get("text") or {}).get("format")
        if fmt:
            if "decision" in fmt["schema"]["properties"]:
                return text(json.dumps(self.verdicts.pop(0)))
            return text(json.dumps({"score": 7, "observations": ["ok"], "must_fix": []}))
        return self.scripts[kw["model"]].pop(0)


@pytest.fixture
def settings(tmp_path):
    s = Settings(workspace=str(tmp_path / "ws"))
    s.limits.shell_requires_approval = True
    return s


def make_kernel(client, settings, tmp_path):
    return Kernel(client, settings, state_dir=str(tmp_path / ".aos"),
                  approve=lambda _: False, backend="openai", web=False)


# -- end to end --------------------------------------------------------------------

def test_delegation_review_revise_then_approve(settings, tmp_path):
    client = FakeOpenAI(
        scripts={
            MANAGER: [
                tool("delegate", task="write hello.txt", tier="junior", review=True),
                text("Done: junior wrote hello.txt"),
            ],
            JUNIOR: [
                tool("write_file", path="hello.txt", content="helo"),
                text("wrote hello.txt"),
                text("wrote hello.txt\n\n## Evidence\nDELIVERABLE: hello.txt\nCLAIM c1: wrote\n"),
                tool("write_file", 1, path="hello.txt", content="hello"),
                text("fixed typo"),
            ],
        },
        verdicts=[
            {"decision": "revise", "summary": "typo", "required_changes": ["fix spelling"]},
            {"decision": "approve", "summary": "good", "required_changes": []},
            {"decision": "approve", "summary": "final ok", "required_changes": []},
        ],
    )
    k = make_kernel(client, settings, tmp_path)
    result = k.run("say hello")

    assert result["status"] == "done"
    assert result["backend"] == "openai"
    assert (tmp_path / "ws" / "hello.txt").read_text() == "hello"
    assert result["verdict"]["decision"] == "approve"
    assert {c["hat"] for c in result["verdict"]["critiques"]} == {
        "white", "red", "black", "yellow", "green"}
    # The process table and spawn log show the OpenAI models, not the Claude ones.
    models = {p["role"]: p["model"] for p in result["processes"]}
    assert models == {"manager": MANAGER, "junior": JUNIOR}
    spawns = [json.loads(line) for line in (tmp_path / ".aos" / "audit.jsonl").open()
              if '"spawn"' in line]
    assert {s["model"] for s in spawns} == {MANAGER, JUNIOR}
    # The junior got the council's feedback in its own conversation.
    junior = next(p for p in result["processes"] if p["role"] == "junior")
    j = k.procs[junior["pid"]]
    assert any("fix spelling" in str(m.get("content")) for m in j.messages)


def test_requests_are_stateless_and_only_offer_kernel_tools(settings, tmp_path):
    client = FakeOpenAI(scripts={MANAGER: [tool("list_dir", path="."), text("empty")]},
                        verdicts=[])
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)
    k.run("look around")

    first, second = client.calls
    for c in (first, second):
        assert c["store"] is False
        assert c["include"] == ["reasoning.encrypted_content"]
        assert c["reasoning"] == {"effort": OPENAI_TIERS["manager"].effort}
        assert all(t["type"] == "function" for t in c["tools"])  # no built-in OpenAI tools
    names = {t["name"] for t in first["tools"]}
    assert "list_dir" in names and "write_file" not in names  # manager lacks fs.write
    # Turn 2 replays turn 1's reasoning item and function call, then the tool result.
    replay = second["input"][1:]
    assert [i["type"] for i in replay] == ["reasoning", "function_call", "function_call_output"]
    assert replay[0]["encrypted_content"] == "enc0"
    assert replay[2]["call_id"] == replay[1]["call_id"] == "call_list_dir_0"


def test_capabilities_still_enforced(settings, tmp_path):
    client = FakeOpenAI(scripts={MANAGER: [
        tool("write_file", path="x.txt", content="nope"),  # manager lacks fs.write
        tool("read_file", 1, path="../../etc/passwd"),  # escapes the workspace
        text("gave up"),
    ]}, verdicts=[])
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)
    k.run("try bad things")

    outputs = [i for i in client.calls[-1]["input"] if i.get("type") == "function_call_output"]
    assert len(outputs) == 2
    assert all(o["output"].startswith("Error") for o in outputs)
    assert not (tmp_path / "ws" / "x.txt").exists()


def test_bad_json_arguments_return_an_error_to_the_model(settings, tmp_path):
    broken = NS(type="function_call", id="fc", call_id="call_x", name="list_dir",
                arguments="{not json", status="completed")
    client = FakeOpenAI(scripts={MANAGER: [resp(broken), text("ok")]}, verdicts=[])
    settings.review_final_answer = False
    make_kernel(client, settings, tmp_path).run("x")
    out = [i for i in client.calls[-1]["input"] if i.get("type") == "function_call_output"]
    assert "not valid JSON" in out[0]["output"]


def test_output_limit_asks_to_continue(settings, tmp_path):
    client = FakeOpenAI(scripts={MANAGER: [
        resp(reasoning(), msg("half an ans"), status="incomplete", reason="max_output_tokens"),
        text("half an answer, finished"),
    ]}, verdicts=[])
    settings.review_final_answer = False
    result = make_kernel(client, settings, tmp_path).run("x")
    assert "finished" in result["answer"]
    assert client.calls[-1]["input"][-1]["content"].startswith("Your reply hit the output limit")


def test_refusal_fails_the_process_not_the_run(settings, tmp_path):
    refusal = NS(type="message", id="m", role="assistant", status="completed",
                 content=[NS(type="refusal", refusal="I can't help with that")])
    client = FakeOpenAI(scripts={MANAGER: [resp(refusal)]}, verdicts=[])
    settings.review_final_answer = False
    result = make_kernel(client, settings, tmp_path).run("x")
    assert "could not complete the task" in result["answer"]
    assert "I can't help with that" in result["answer"]


def test_budget_stops_the_run(settings, tmp_path):
    client = FakeOpenAI(scripts={MANAGER: [tool("list_dir", n, path=".") for n in range(50)]},
                        verdicts=[])
    settings.review_final_answer = False
    settings.limits.max_cost_usd = 0.02  # one Astra call here costs ~$0.016
    result = make_kernel(client, settings, tmp_path).run("loop forever")
    assert result["status"] == "budget_exceeded"
    assert len(client.calls) <= 3


# -- council / structured output ---------------------------------------------------

def test_structured_uses_json_schema_and_rejects_bad_json(tmp_path):
    from agentic_os.council import CRITIQUE_FORMAT, StructuredOutputError

    seen = []
    replies = [text('{"score": 8, "observations": [], "must_fix": []}'), text("not json")]

    def create(**kw):
        seen.append(kw)
        return replies.pop(0)

    b = OpenAIBackend(NS(responses=NS(create=create)), 1.0, AuditLog(tmp_path / "a.jsonl"))
    data = b.structured(pid="g:white", tier_name="senior", system="s", prompt="p",
                        output_format=CRITIQUE_FORMAT)
    assert data["score"] == 8
    fmt = seen[0]["text"]["format"]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True and fmt["name"]
    assert "tools" not in seen[0]  # council calls get no tools at all
    with pytest.raises(StructuredOutputError):
        b.structured(pid="g:white", tier_name="senior", system="s", prompt="p",
                     output_format=CRITIQUE_FORMAT)


def test_structured_joins_content_block_prompts(tmp_path):
    seen = []

    def create(**kw):
        seen.append(kw)
        return text("{}")

    b = OpenAIBackend(NS(responses=NS(create=create)), 1.0, AuditLog(tmp_path / "a.jsonl"))
    b.structured(pid="p", tier_name="junior", system="s",
                 prompt=[{"type": "text", "text": "dossier "}, {"type": "text", "text": "tail"}],
                 output_format={"type": "json_schema", "schema": {"type": "object"}})
    assert seen[0]["input"] == [{"role": "user", "content": "dossier tail"}]


# -- pure helpers ------------------------------------------------------------------

def test_kernel_tool_schemas_are_strict_compatible(settings, tmp_path):
    k = make_kernel(FakeOpenAI({}, []), settings, tmp_path)
    m = k.spawn("manager", "g", None)
    s = k.spawn("senior", "t", m)
    tools = function_tools(k.tools_for(m) + k.tools_for(s))
    assert tools and all(t["strict"] for t in tools), [t["name"] for t in tools if not t["strict"]]


def test_strict_ok():
    good = {"type": "object", "properties": {"a": {"type": "string"},
            "b": {"type": "array", "items": {"type": "object", "properties": {"c": {}},
                                             "required": ["c"], "additionalProperties": False}}},
            "required": ["a", "b"], "additionalProperties": False}
    assert strict_ok(good)
    assert not strict_ok({**good, "required": ["a"]})  # b is optional
    assert not strict_ok({**good, "additionalProperties": True})
    nested_bad = json.loads(json.dumps(good))
    del nested_bad["properties"]["b"]["items"]["additionalProperties"]
    assert not strict_ok(nested_bad)
    assert text_format({"type": "json_schema", "schema": good})["strict"] is True


def test_cost_of():
    astra = OPENAI_TIERS["manager"]  # $8 in, $0.40 cached, $10 cache write, $40 out
    u = NS(input_tokens=1_000_000, output_tokens=100_000,
           input_tokens_details=NS(cached_tokens=500_000, cache_write_tokens=100_000))
    # 400k uncached * 8 + 500k cached * 0.40 + 100k written * 10 + 100k out * 40, per 1M,
    # all at the long-context rates (input > 272K): input side x2, output x1.5.
    expected = ((0.4 * 8 + 0.5 * 0.40 + 0.1 * 10) * 2 + 0.1 * 40 * 1.5)
    assert OpenAIBackend.cost_of(astra, u) == pytest.approx(expected)
    small = NS(input_tokens=1000, output_tokens=200, input_tokens_details=None)
    assert OpenAIBackend.cost_of(astra, small) == pytest.approx((1000 * 8 + 200 * 40) / 1e6)
    assert OpenAIBackend.cost_of(astra, None) == 0.0


def test_function_output_sends_screenshots_as_images():
    out = NS(text="clicked", images=[b"\x89PNG fake"])
    parts = function_output(out)
    assert parts[0] == {"type": "input_text", "text": "clicked"}
    assert parts[1]["type"] == "input_image"
    assert parts[1]["image_url"].startswith("data:image/png;base64,")
    assert function_output("plain") == "plain"


def test_as_input_item_handles_sdk_objects():
    from openai.types.responses import ResponseFunctionToolCall

    item = ResponseFunctionToolCall(type="function_call", call_id="c1", name="list_dir",
                                    arguments='{"path": "."}')
    d = as_input_item(item)
    assert d == {"type": "function_call", "call_id": "c1", "name": "list_dir",
                 "arguments": '{"path": "."}'}
    assert as_input_item({"type": "x"}) == {"type": "x"}


# -- through the real openai SDK (HTTP faked, no key or network needed) ------------

def test_real_sdk_round_trip(settings, tmp_path):
    """The real openai client builds our requests and parses the responses; only the
    HTTP layer is faked. Checks request JSON, response parsing and item replay."""
    import httpx2 as httpx  # the HTTP library openai 3.x uses
    import openai

    bodies = []

    def body(output, n):
        return {"id": f"resp_{n}", "object": "response", "created_at": 0, "status": "completed",
                "model": MANAGER, "output": output, "parallel_tool_calls": True,
                "tool_choice": "auto", "tools": [], "error": None, "incomplete_details": None,
                "usage": {"input_tokens": 1200, "output_tokens": 80, "total_tokens": 1280,
                          "input_tokens_details": {"cached_tokens": 1000},
                          "output_tokens_details": {"reasoning_tokens": 30}}}

    turns = [
        [{"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ENC"},
         {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "list_dir",
          "arguments": "{\"path\": \".\"}", "status": "completed"}],
        [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
          "content": [{"type": "output_text", "text": "The workspace is empty.",
                       "annotations": []}]}],
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/responses")
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=body(turns[len(bodies) - 1], len(bodies)))

    client = openai.OpenAI(api_key="test-key", base_url="https://example.invalid/v1",
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)
    result = k.run("what is in the workspace?")

    assert result["answer"] == "The workspace is empty."
    first, second = bodies
    assert first["store"] is False and first["model"] == MANAGER
    assert any(t["name"] == "list_dir" and t["strict"] for t in first["tools"])
    # The parsed SDK objects were replayed as plain JSON items, in order.
    replay = second["input"][1:]
    assert [i["type"] for i in replay] == ["reasoning", "function_call", "function_call_output"]
    assert replay[0]["encrypted_content"] == "ENC" and replay[2]["call_id"] == "call_1"
    # Cost: 200 uncached + 1000 cached input, 80 output, at Astra prices.
    tier = OPENAI_TIERS["manager"]
    one = (200 * tier.input_price + 1000 * tier.cached_input_price + 80 * tier.output_price) / 1e6
    assert k.backend.spent_usd == pytest.approx(2 * one)
