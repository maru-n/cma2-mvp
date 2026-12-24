import asyncio

import pytest
from helpers import COUNTER, failures, kernel_with, kinds, proposing, rule, run, settle, spec

from cma2 import CMAError, Runtime, snapshot


def test_modules_overlap_but_one_module_never_does():
    async def scenario():
        barrier = asyncio.Barrier(2)
        active, overlaps = set(), []

        async def meet(module, event, context):
            overlaps.append(module["id"] in active)
            active.add(module["id"])
            await barrier.wait()  # passes only if both Modules are inside at once
            active.discard(module["id"])
            return {"state": module["state"], "actions": []}

        kernel, (a, b) = kernel_with({"meet": meet}, spec("A", rule("meet")), spec("B", rule("meet")))
        for target in (a, a, b, b):
            kernel.send(target, {})
        await settle(kernel)
        assert overlaps == [False] * 6
        assert failures(kernel) == []

    run(scenario())


def test_max_active_is_respected():
    async def scenario():
        gate, started = asyncio.Event(), []

        async def hold(module, event, context):
            started.append(module["id"])
            await gate.wait()
            return {"state": {}, "actions": []}

        kernel, ids = kernel_with(
            {"hold": hold}, *[spec(behavior=rule("hold"))] * 3, policy={"max_active": 2}
        )
        runtime = Runtime(kernel)
        runtime.resume()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert started == ids[:2]
        gate.set()
        await runtime.wait_idle()
        assert started == ids

    run(scenario())


def test_messages_are_fifo_and_sources_are_set_by_the_kernel():
    async def log(module, event, context):
        seen = module["state"].get("seen", []) + [[event["source"], event["payload"]]]
        return {"state": {"seen": seen}, "actions": []}

    kernel, (target, sender) = kernel_with(
        {
            "log": log,
            "talk": proposing(
                {"op": "message.send", "target": "m-001", "data": 1},
                {"op": "message.send", "target": "m-001", "data": 2},
                on="birth",
            ),
        },
        spec(behavior=rule("log")),
        spec(behavior=rule("talk")),
    )
    kernel.send(target, 0)
    run(settle(kernel))
    assert kernel.inspect(target)["state"]["seen"][1:] == [["human", 0], [sender, 1], [sender, 2]]


def test_blackboard_entry_is_visible_to_another_module_only_with_permission():
    async def look(module, event, context):
        return {"state": {"saw": context["blackboards"]}, "actions": []}

    kernel, (reader, blind) = kernel_with(
        {"look": look},
        spec(behavior=rule("look")),
        spec(behavior=rule("look"), capabilities=[]),
    )
    kernel.append("public", {"text": "finding"})
    run(settle(kernel))
    assert kernel.inspect(reader)["state"]["saw"]["public"][0]["data"] == {"text": "finding"}
    assert kernel.inspect(blind)["state"]["saw"] == {}


def test_handlers_only_receive_copies():
    async def vandal(module, event, context):
        module["behavior"].clear()
        module["capabilities"].append("module.create")
        context["blackboards"]["public"].clear()
        return {"state": {}, "actions": []}

    kernel, (m,) = kernel_with(
        {"vandal": vandal}, spec(behavior=rule("vandal"), capabilities=["blackboard.read"])
    )
    kernel.append("public", 1)
    run(settle(kernel))
    record = kernel.inspect(m)
    assert record["behavior"] == rule("vandal") and record["capabilities"] == ["blackboard.read"]
    assert len(kernel.board("public")) == 1


def test_a_module_changes_the_population_by_itself():
    kernel, (m,) = kernel_with(
        {
            "evolve": proposing(
                {"op": "module.clone", "source": "self", "overrides": {"name": "Copy", "behavior": COUNTER}},
                {"op": "module.create", "spec": spec("New", capabilities=["message.send"])},
                {"op": "self.modify", "behavior": rule("end")},
                on="birth",
            ),
            "end": proposing({"op": "self.terminate"}),
        },
        spec("Origin", rule("evolve")),
    )
    kernel.send(m, "end")
    run(settle(kernel))
    assert [(x["name"], x["lifecycle"]) for x in kernel.modules()] == [
        ("Origin", "terminated"), ("Copy", "alive"), ("New", "alive"),
    ]
    for child in ("m-002", "m-003"):
        assert kernel.inspect(child)["lineage"] == {"parent_id": m, "generation": 1}
    assert {"module.cloned", "module.created", "module.modified", "module.terminated"} <= set(kinds(kernel))


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "message.send", "target": "m-999", "data": 1},
        {"op": "message.send", "target": "m-002", "data": 1},  # the child of the same Turn
        {"op": "message.send", "target": "m-001", "data": 1, "source": "human"},
        {"op": "blackboard.append", "board": "nowhere", "data": 1},
        {"op": "blackboard.append", "board": "public", "data": "x" * 70_000},
        {"op": "blackboard.append", "board": "public", "data": float("nan")},
        {"op": "blackboard.append", "board": "public", "data": "\ud800"},
        {"op": "module.clone", "source": "m-000"},
        {"op": "module.clone", "source": "self", "overrides": {"id": "m-001"}},
        {"op": "module.clone", "source": "self", "overrides": {"lineage": {}}},
        {"op": "module.create", "spec": spec(behavior=rule("no_such_handler"))},
        {"op": "self.modify", "behavior": {"type": "python", "code": "1"}},
        {"op": "blackboard.read"},
        {"op": "shell"},
        {"op": ["message.send"]},
        "message.send",
        None,
    ],
)
def test_one_invalid_action_discards_the_whole_turn(bad):
    good = [
        {"op": "blackboard.append", "board": "public", "data": "good"},
        {"op": "module.clone", "source": "self", "overrides": {"behavior": COUNTER}},
        {"op": "message.send", "target": "m-001", "data": "good"},
    ]
    kernel, (m,) = kernel_with(
        {"mixed": proposing(*good, bad, state={"changed": True})},
        spec(behavior=rule("mixed"), state={"changed": False}),
    )
    kernel.send(m, "go")
    run(settle(kernel))
    record = kernel.inspect(m)
    assert record["state"] == {"changed": False} and record["revision"] == 1  # birth only
    assert record["mailbox"] == []
    assert kernel.board("public") == [] and len(kernel.modules()) == 1
    assert len(failures(kernel)) == 1 and failures(kernel)[0].startswith("action")
    assert kernel.system.usage["events_started"] == 2
    assert kernel.create(spec()) == "m-002"  # a discarded ID was never issued


@pytest.mark.parametrize(
    "result",
    [None, [], {}, {"state": {}}, {"state": [], "actions": []}, {"state": {}, "actions": {}},
     {"state": {}, "actions": [], "id": "m-009"}, {"state": {}, "actions": [], "\ud800": 1}, {"state": {"x": {1, 2}}, "actions": []},
     {"state": {"x": "y" * 70_000}, "actions": []},
     {"state": {}, "actions": [{"op": "self.sleep"}] * 65}],
)
def test_malformed_results_are_failures(result):
    async def handler(module, event, context):
        return result

    kernel, (m,) = kernel_with({"bad": handler}, spec(behavior=rule("bad"), state={"kept": 1}))
    run(settle(kernel))
    assert len(failures(kernel)) == 1
    assert kernel.inspect(m)["state"] == {"kept": 1}


def test_terminate_must_be_last_and_drops_waiting_events():
    kernel, (early, late) = kernel_with(
        {
            "early": proposing({"op": "self.terminate"}, {"op": "self.sleep"}),
            "late": proposing({"op": "self.terminate"}),
        },
        spec(behavior=rule("early")),
        spec(behavior=rule("late")),
    )
    for m in (early, late, late):
        kernel.send(m, 1)
    run(settle(kernel))
    assert kernel.inspect(early)["lifecycle"] == "alive"
    assert kernel.inspect(late)["lifecycle"] == "terminated"
    dropped = [h for h in kernel.history() if h["kind"] == "event.dropped"]
    assert [e["id"] for e in dropped[0]["events"]] == ["e-005"]
    with pytest.raises(CMAError, match="terminated"):
        kernel.send(late, 1)


def test_sleeping_module_keeps_messages_until_woken():
    async def scenario():
        kernel, (m,) = kernel_with(
            {"nap": proposing({"op": "self.sleep"}, on="birth")}, spec(behavior=rule("nap"))
        )
        kernel.send(m, 1)
        await settle(kernel)
        assert kernel.inspect(m)["lifecycle"] == "sleeping"
        kernel.send(m, 2)
        assert len(kernel.inspect(m)["mailbox"]) == 2
        kernel.wake(m)
        await settle(kernel)
        assert kernel.inspect(m)["mailbox"] == [] and kernel.inspect(m)["revision"] == 4

    run(scenario())


def test_timeout_and_exceptions_fail_the_turn_without_leaking_details():
    async def hang(module, event, context):
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                if event["type"] == "birth":
                    raise
                return {"state": {"late": True}, "actions": []}  # ignores the cancellation

    async def crash(module, event, context):
        raise RuntimeError("password=hunter2")

    kernel, (a, _) = kernel_with(
        {"hang": hang, "crash": crash},
        spec(behavior=rule("hang")),
        spec(behavior=rule("crash")),
        policy={"turn_timeout_s": 0.05},
    )
    kernel.send(a, 1)
    run(settle(kernel))
    assert sorted(failures(kernel)) == [
        "handler raised RuntimeError", "timeout after 0.05 s", "timeout after 0.05 s",
    ]
    assert kernel.inspect(a)["state"] == {}
    assert "hunter2" not in str(kernel.history())


def test_event_budget_stops_dispatch_and_is_observable():
    async def scenario():
        kernel, (m,) = kernel_with(
            {"loop": proposing({"op": "message.send", "target": "m-001", "data": 0})},
            spec(behavior=rule("loop")),
            policy={"max_events": 5},
        )
        kernel.send(m, 0)
        await settle(kernel)
        assert kernel.system.usage["events_started"] == 5
        assert kernel.exhausted() == ["max_events"]
        assert "budget.exhausted" in kinds(kernel)
        assert len(kernel.inspect(m)["mailbox"]) == 1  # not lost
        kernel.set_policy("max_events", 7)
        await settle(kernel)
        assert kernel.system.usage["events_started"] == 7

    run(scenario())


def test_module_and_mailbox_limits():
    kernel, (m, full) = kernel_with(
        {
            "grow": proposing(
                {"op": "module.clone", "source": "self", "overrides": {"behavior": COUNTER}},
                {"op": "module.clone", "source": "self", "overrides": {"behavior": COUNTER}},
            ),
            "spam": proposing(
                *[{"op": "message.send", "target": "m-001", "data": 0}] * 4, on="birth"
            ),
        },
        spec(behavior=rule("grow")),
        spec(behavior=rule("spam")),
        policy={"max_modules": 3, "max_mailbox": 3},
    )
    kernel.send(m, 1)
    kernel.send(m, 2)
    with pytest.raises(CMAError, match="full"):
        kernel.send(m, 3)
    run(settle(kernel))
    assert len(kernel.modules()) == 2
    assert sorted(e.split(": ")[-1].split(" ")[0] for e in failures(kernel)) == ["more", "more", "the"]


def test_pause_waits_for_the_running_turn_and_keeps_waiting_events(tmp_path):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(module, event, context):
            entered.set()
            await release.wait()
            return {"state": {"done": event["type"]}, "actions": []}

        kernel, (m,) = kernel_with({"slow": slow}, spec(behavior=rule("slow")))
        kernel.send(m, 1)
        runtime = Runtime(kernel)
        runtime.resume()
        await entered.wait()
        with pytest.raises(CMAError, match="pause"):
            snapshot(kernel, tmp_path / "x.json")
        with pytest.raises(CMAError, match="pause"):
            kernel.terminate(m)

        pausing = asyncio.create_task(runtime.pause())
        await asyncio.sleep(0)
        assert runtime.status == "pausing" and not pausing.done()
        with pytest.raises(CMAError, match="pause"):
            snapshot(kernel, tmp_path / "x.json")
        runtime.send(m, 2)  # still accepted, not started
        release.set()
        await pausing
        assert runtime.status == "paused"
        assert kernel.inspect(m)["state"] == {"done": "birth"}
        assert [e["payload"] for e in kernel.inspect(m)["mailbox"]] == [1, 2]
        assert not (tmp_path / "x.json").exists()

    run(scenario())
