import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from helpers import COUNTER, LLM, failures, kernel_with, rule, run, settle, spec

from cma2 import CMAError, load_seed, snapshot
from cma2.llm import FakeProvider, OpenAIProvider, build_request
from test_image import EXAMPLES


def reply(*actions, **state):
    return {"state": state, "actions": list(actions)}


def test_llm_clones_modifies_and_terminates(tmp_path):
    critic = {"type": "llm", "prompt": "Criticize.", "model": "default"}

    def respond(request):
        view = json.loads(request.user)
        if "Criticize." in request.system.split("Behavior:")[-1]:
            return reply(
                {"op": "message.send", "target": view["module"]["lineage"]["parent_id"], "data": "weak"},
                {"op": "self.terminate"},
            )
        if view["event"]["type"] == "birth":
            return reply(
                {"op": "module.clone", "source": "self", "inherit_state": False,
                 "overrides": {"name": "Critic", "behavior": critic}},
                memory=["born"],
            )
        return reply({"op": "self.modify", "behavior": COUNTER}, memory=["born", view["event"]["payload"]])

    kernel = load_seed(EXAMPLES / "llm_seed.json")
    run(settle(kernel, FakeProvider(respond)))
    assert failures(kernel) == []
    assert kernel.inspect("m-001")["behavior"] == COUNTER
    assert kernel.inspect("m-001")["state"] == {"memory": ["born", "weak"]}
    assert kernel.inspect("m-002")["lifecycle"] == "terminated"
    assert kernel.system.usage == {"events_started": 3, "llm_calls_started": 3}
    snapshot(kernel, tmp_path / "llm.json")


@pytest.mark.parametrize(
    "output",
    ["", "I think so.", "[]", '{"state": {}}', '```json\n{"state": {}, "actions": []}\n```',
     '{"state": {"x": NaN}, "actions": []}', '{"state": {"x": "\\ud800"}, "actions": []}',
     reply({"op": "message.send", "target": "nobody", "data": 1}), reply({"op": "exec", "code": "1"})],
)
def test_invalid_llm_output_changes_nothing(output):
    kernel, (m,) = kernel_with(None, spec(behavior=LLM, state={"kept": 1}))
    run(settle(kernel, FakeProvider([output])))
    assert len(failures(kernel)) == 1
    assert kernel.inspect(m)["state"] == {"kept": 1}
    assert kernel.system.usage["llm_calls_started"] == 1  # spent, not retried


def test_llm_budget_keeps_events_and_lets_rules_continue():
    kernel, (llm, counter) = kernel_with(None, spec(behavior=LLM), spec(), policy={"max_llm_calls": 1})
    for m in (llm, llm, counter):
        kernel.send(m, 1)
    provider = FakeProvider(lambda request: reply())
    run(settle(kernel, provider))
    assert len(provider.requests) == 1 and kernel.exhausted() == ["max_llm_calls"]
    assert len(kernel.inspect(llm)["mailbox"]) == 2
    assert kernel.inspect(counter)["state"]["count"] == 1


def test_without_a_provider_the_turn_fails_explicitly():
    kernel, _ = kernel_with(None, spec(behavior=LLM))
    run(settle(kernel))
    assert failures(kernel) == ["no LLM provider is enabled"]
    assert kernel.system.usage["llm_calls_started"] == 0


def test_raw_output_is_recorded_only_on_request():
    for record in (False, True):
        kernel, _ = kernel_with(None, spec(behavior=LLM))
        run(settle(kernel, FakeProvider(["not json"]), record_llm_raw=record))
        assert ("not json" in str(kernel.history())) is record


def test_prompt_contains_only_what_the_module_may_use():
    kernel, (m, _) = kernel_with(
        None,
        spec(behavior=LLM, capabilities=["blackboard.append", "self.sleep"]),
        spec("Other", state={"private": "s3cret"}),
    )
    kernel.append("public", "unreadable")
    request = build_request(*_views(kernel, m))
    variants = request.schema["properties"]["actions"]["items"]["anyOf"]
    assert [v["properties"]["op"]["const"] for v in variants] == ["blackboard.append", "self.sleep"]
    assert "unreadable" not in request.user and "s3cret" not in request.user
    assert "Other" in request.user and "public" in request.user


def test_prompt_keeps_the_newest_entries_when_blackboards_are_large():
    kernel, (m,) = kernel_with(None, spec(behavior=LLM), boards=("a", "b"))
    for i in range(6):
        kernel.append("ab"[i % 2], f"{i}" + "x" * 20_000)
    user = json.loads(build_request(*_views(kernel, m)).user)
    kept = [e["data"][0] for name in "ab" for e in user["blackboards"][name]]
    assert sorted(kept) == ["3", "4", "5"] and user["older_entries_omitted"] == 3


def _views(kernel, module_id):
    activation = kernel.begin_turn(module_id, charge_llm=False)
    return activation.view, activation.event, activation.context


# --- live adapter, without network ------------------------------------------


def test_live_adapter_needs_explicit_configuration(monkeypatch):
    monkeypatch.delenv("CMA2_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(CMAError, match="CMA2_MODEL"):
        OpenAIProvider.from_env()
    monkeypatch.setenv("CMA2_MODEL", "some-model")
    monkeypatch.setitem(sys.modules, "openai", None)
    with pytest.raises(CMAError, match="extra"):
        OpenAIProvider.from_env()


def stub_client(respond):
    calls = []

    async def create(**arguments):
        calls.append(arguments)
        return respond()

    completions = SimpleNamespace(create=create)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), calls


def answer(content, finish_reason="stop"):
    message = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish_reason, message=message)])


def test_live_adapter_request_and_result():
    client, calls = stub_client(lambda: answer(json.dumps(reply(seen=1))))
    kernel, (m,) = kernel_with(None, spec(behavior=LLM))
    run(settle(kernel, OpenAIProvider(client, "some-model")))
    assert kernel.inspect(m)["state"] == {"seen": 1}
    assert calls[0]["model"] == "some-model" and calls[0]["max_completion_tokens"] > 0


def test_live_adapter_errors_do_not_leak_or_retry():
    def refuse():
        raise PermissionError("Incorrect API key provided: sk-secret")

    for respond, expected in (
        (refuse, "live LLM: PermissionError"),
        (lambda: answer("{", "length"), "live LLM: no complete answer (finish_reason=length)"),
        (lambda: SimpleNamespace(choices=[]), "live LLM: empty response"),
    ):
        client, calls = stub_client(respond)
        kernel, _ = kernel_with(None, spec(behavior=LLM))
        run(settle(kernel, OpenAIProvider(client, "some-model")))
        assert failures(kernel) == [expected] and len(calls) == 1
        assert "sk-secret" not in json.dumps(kernel.system.to_dict())


def test_openai_sdk_accepts_the_request(monkeypatch):
    """Drive the real SDK against a local server, when the extra is installed."""
    pytest.importorskip("openai")
    received = []

    async def serve(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = next(int(l.split(":")[1]) for l in head.splitlines() if l.lower().startswith("content-length"))
        received.append(json.loads(await reader.readexactly(length)))
        body = json.dumps(
            {
                "id": "x", "object": "chat.completion", "created": 0, "model": "some-model",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(reply(ok=True))}}],
            }
        ) if len(received) == 1 else '{"error": {"message": "sk-secret"}}'
        status = "200 OK" if len(received) == 1 else "500 Oops"
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode()
        )
        await writer.drain()
        writer.close()

    async def scenario():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
        monkeypatch.setenv("CMA2_MODEL", "some-model")
        kernel, (m,) = kernel_with(None, spec(behavior=LLM))
        kernel.send(m, 1)
        await settle(kernel, OpenAIProvider.from_env())
        server.close()
        return kernel, m

    kernel, m = run(scenario())
    assert kernel.inspect(m)["state"] == {"ok": True}
    assert received[0]["response_format"] == {"type": "json_object"}
    assert failures(kernel) == ["live LLM: InternalServerError (HTTP 500)"]
    assert len(received) == 2  # no SDK retry
