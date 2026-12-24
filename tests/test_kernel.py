import pytest
from helpers import COUNTER, failures, kernel_with, proposing, rule, run, settle, spec

from cma2 import CMAError, model


def test_clone_is_an_independent_module():
    kernel, (parent,) = kernel_with(
        None, spec("P", rule("worker", board="public"), {"memory": [1]}, ["message.send", "self.sleep"])
    )
    kernel.send(parent, "for the parent only")
    empty = kernel.clone(parent)
    heir = kernel.clone(parent, inherit_state=True, overrides={"name": "Heir", "capabilities": []})
    kernel.modify(parent, COUNTER)

    child = kernel.inspect(empty)
    assert child["state"] == {} and child["revision"] == 0
    assert child["behavior"] == rule("worker", board="public")  # not the parent's new Behavior
    assert child["capabilities"] == ["message.send", "self.sleep"]
    assert child["lineage"] == {"parent_id": parent, "generation": 1}
    assert [e["type"] for e in child["mailbox"]] == ["birth"]
    assert kernel.inspect(heir)["state"] == {"memory": [1]}
    assert kernel.inspect(heir)["capabilities"] == []
    assert kernel.inspect(kernel.clone(heir))["lineage"]["generation"] == 2


def test_clone_inherits_the_state_of_the_same_turn():
    clone = {"op": "module.clone", "source": "self", "inherit_state": True, "overrides": {"behavior": COUNTER}}
    kernel, _ = kernel_with(
        {"split": proposing(clone, state={"new": 1}, on="birth")}, spec(behavior=rule("split"), state={"old": 1})
    )
    run(settle(kernel))
    assert kernel.inspect("m-002")["state"] == {"new": 1, "count": 0}
    assert kernel.inspect("m-001")["state"] == {"new": 1}


@pytest.mark.parametrize("op", ["module.clone", "module.create"])
def test_children_cannot_gain_capabilities(op):
    more = ["message.send", op]
    action = (
        {"op": op, "source": "self", "overrides": {"capabilities": more}}
        if op == "module.clone"
        else {"op": op, "spec": spec(capabilities=more)}
    )
    kernel, _ = kernel_with(
        {"escalate": proposing(action, on="birth")}, spec(behavior=rule("escalate"), capabilities=[op])
    )
    run(settle(kernel))
    assert "exceeds" in failures(kernel)[0] and len(kernel.modules()) == 1


@pytest.mark.parametrize(
    "action",
    [
        {"op": "message.send", "target": "m-001", "data": 1},
        {"op": "blackboard.append", "board": "public", "data": 1},
        {"op": "module.create", "spec": spec()},
        {"op": "module.clone", "source": "self"},
        {"op": "self.modify", "behavior": COUNTER},
        {"op": "self.sleep"},
        {"op": "self.terminate"},
    ],
)
def test_every_action_needs_its_capability(action):
    others = [c for c in model.CAPABILITIES if c != action["op"]]
    kernel, _ = kernel_with(
        {"try": proposing(action, on="birth")}, spec(behavior=rule("try"), capabilities=others)
    )
    run(settle(kernel))
    assert failures(kernel) == [f"action 0: {action['op']}: permission denied"]


def test_terminated_modules_stay_terminated_and_ids_are_not_reused():
    kernel, (m,) = kernel_with(None, spec(), policy={"max_modules": 1})
    with pytest.raises(CMAError, match="living"):
        kernel.create(spec())
    kernel.terminate(m)
    for operation in (kernel.wake, kernel.sleep, kernel.clone, kernel.terminate):
        with pytest.raises(CMAError, match="terminated"):
            operation(m)
    assert kernel.create(spec()) == "m-002"  # a tombstone does not count as living


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "x"},
        {**spec(), "id": "m-007"},
        spec(name="a\x1b[2J"),
        spec(behavior={"type": "rule", "handler": "os.system"}),
        spec(behavior={"type": "llm", "prompt": "x", "model": "other"}),
        spec(behavior={"type": "llm", "prompt": "x" * 70_000}),
        spec(capabilities=["shell.run"]),
        spec(state={"deep": [[]]} | {"k": 1 << 20000}),
    ],
)
def test_invalid_specs_are_refused(bad):
    kernel, _ = kernel_with()
    before = kernel.system.to_dict()
    with pytest.raises(CMAError):
        kernel.create(bad)
    assert kernel.system.to_dict() == before


def test_total_size_is_bounded(monkeypatch):
    monkeypatch.setattr(model, "MAX_CONTENT_BYTES", 3000)
    kernel, (m,) = kernel_with(None, spec())
    with pytest.raises(CMAError, match="exceed"):
        for _ in range(100):
            kernel.append("public", "x" * 500)
    run(settle(kernel))  # Turns still finish
    assert kernel.inspect(m)["mailbox"] == []


def test_history_is_bounded(monkeypatch):
    monkeypatch.setattr(model, "MAX_HISTORY_ENTRIES", 10)
    kernel, (m,) = kernel_with(None, spec(), policy={"max_mailbox": 100})
    for i in range(20):
        kernel.append("public", i)
    assert [h["seq"] for h in kernel.history()] == list(range(12, 22))


def test_policy_cannot_go_below_current_occupancy():
    kernel, _ = kernel_with(None, spec(), spec())
    for key, value in (("max_modules", 1), ("max_active", 0), ("turn_timeout_s", 0), ("nope", 1)):
        with pytest.raises(CMAError):
            kernel.set_policy(key, value)
