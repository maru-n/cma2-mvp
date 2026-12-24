"""Trusted rule handlers.

A handler receives copies and returns a proposal; the Kernel decides:

    async def handle(module_view, event, context) -> {"state": {...}, "actions": [...]}

An Image stores only the handler name and config. Changing what a handler does
means changing model.RUNTIME_VERSION.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from . import rules_evolution, rules_robot

Handler = Callable[[dict, dict, dict], Awaitable[dict[str, Any]]]


def _result(state: dict, *actions: dict) -> dict[str, Any]:
    return {"state": state, "actions": list(actions)}


async def counter(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Count messages and remember the last one."""
    state = module["state"]
    state.setdefault("count", 0)
    if event["type"] == "message":
        state["count"] += 1
        state["last"] = event["payload"]
    return _result(state)


async def replicator(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Clone itself into a Worker and a Temporary, then become a counter on the first report.

    The children get another Behavior, so replication does not chain.
    """
    state = module["state"]
    if event["type"] == "birth":
        state["phase"] = "waiting"
        return _result(
            state,
            *(
                {
                    "op": "module.clone",
                    "source": "self",
                    "inherit_state": False,
                    "overrides": {
                        "name": handler.capitalize(),
                        "behavior": {"type": "rule", "handler": handler, "config": {}},
                    },
                }
                for handler in ("worker", "temporary")
            ),
        )
    state["phase"] = "settled"
    state["report"] = {"from": event["source"], "data": event["payload"]}
    return _result(
        state,
        {"op": "self.modify", "behavior": {"type": "rule", "handler": "counter", "config": {}}},
    )


async def worker(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Write to a Blackboard for every Event, and report to the parent once, at birth."""
    state = module["state"]
    board = module["behavior"]["config"].get("board", "public")
    state["entries_seen"] = len(context["blackboards"].get(board, []))
    if event["type"] == "birth":
        state["handled"] = 0
        actions = [{"op": "blackboard.append", "board": board, "data": {"text": "worker started"}}]
        parent = module["lineage"]["parent_id"]
        if any(m["id"] == parent for m in context["modules"]):
            actions.append({"op": "message.send", "target": parent, "data": {"text": "ready"}})
        return _result(state, *actions)
    state["handled"] = state.get("handled", 0) + 1
    return _result(
        state,
        {"op": "blackboard.append", "board": board, "data": {"handled": event["payload"]}},
    )


async def temporary(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Leave a note, which outlives its author, and terminate."""
    board = module["behavior"]["config"].get("board", "public")
    return _result(
        module["state"],
        {"op": "blackboard.append", "board": board, "data": {"text": "temporary was here"}},
        {"op": "self.terminate"},
    )


RULES: dict[str, Handler] = {
    "counter": counter,
    "replicator": replicator,
    "worker": worker,
    "temporary": temporary,
    **rules_evolution.RULES,
    **rules_robot.RULES,
}
