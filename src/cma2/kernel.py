"""The Kernel: the only code that changes a System.

Every change, whether proposed by a Module or made by a human, is applied to a
transaction and published at once, or not at all. The methods contain no
``await``, so on the asyncio loop each one is a critical section: that is the
short commit lock, and it is never held while a handler or an LLM is running.
Call the Kernel only from the thread that runs the loop.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from . import model
from .errors import CMAError
from .model import HUMAN, KERNEL, Event, Module, System

SPEC_OPTIONAL = ("state", "capabilities")
OVERRIDES = ("name", "behavior", "state", "capabilities")


@dataclass
class Activation:
    """One reserved Event, with the copies its handler may look at."""

    module_id: str
    revision: int
    event_id: str
    behavior: dict[str, Any]
    view: dict[str, Any]
    event: dict[str, Any]
    context: dict[str, Any]
    raw_response: str | None = None


class Kernel:
    def __init__(self, system: System, handlers: Mapping[str, Callable]):
        self.system = system
        self.handlers = handlers
        self.inflight: dict[str, Activation] = {}
        self.changes = 0  # lets the Shell notice unsaved work
        self._module_bytes = {i: _module_size(m) for i, m in system.modules.items()}
        self._board_bytes = sum(
            len(model.encode(e)) for board in system.blackboards.values() for e in board
        )
        self._history_bytes = [len(model.encode(h)) for h in system.history]

    # --- observation (copies only) ----------------------------------------

    def modules(self) -> list[dict[str, Any]]:
        return [
            {
                "id": m.id,
                "name": m.name,
                "lifecycle": m.lifecycle,
                "active": m.id in self.inflight,
                "mailbox": len(m.mailbox),
            }
            for m in self.system.modules.values()
        ]

    def inspect(self, module_id: str) -> dict[str, Any]:
        return self._existing(module_id).to_dict()

    def boards(self) -> dict[str, int]:
        return {name: len(entries) for name, entries in self.system.blackboards.items()}

    def board(self, name: str) -> list[dict[str, Any]]:
        self._require_board(name)
        return copy.deepcopy(self.system.blackboards[name])

    def history(self, last: int = 0) -> list[dict[str, Any]]:
        """The last n entries, or all of them for 0."""
        return copy.deepcopy(self.system.history[-last:])

    def exhausted(self) -> list[str]:
        """Budgets that currently stop dispatch."""
        policy, usage = self.system.policy, self.system.usage
        result = []
        if usage["events_started"] >= policy["max_events"]:
            result.append("max_events")
        if usage["llm_calls_started"] >= policy["max_llm_calls"]:
            result.append("max_llm_calls")
        return result

    # --- administration by a human ----------------------------------------

    def send(self, target: str, data: Any) -> str:
        """Allowed in every status, so a running System can be talked to."""
        tx = _Transaction(self)
        event_id = tx.deliver(HUMAN, target, data)
        tx.record("human.message", target=target, event=event_id, data=_brief(data))
        tx.commit()
        return event_id

    def append(self, board: str, data: Any) -> str:
        self._require_paused()
        tx = _Transaction(self)
        entry_id = tx.append(HUMAN, board, data)
        tx.record("human.append", board=board, entry=entry_id, data=_brief(data))
        tx.commit()
        return entry_id

    def create(self, spec: Any) -> str:
        self._require_paused()
        tx = _Transaction(self)
        module_id = tx.create(spec, creator=None)
        tx.commit()
        return module_id

    def clone(self, source: str, inherit_state: bool = False, overrides: Any = None) -> str:
        self._require_paused()
        tx = _Transaction(self)
        module_id = tx.clone(self._living(source), inherit_state, overrides or {}, by=HUMAN)
        tx.commit()
        return module_id

    def modify(self, module_id: str, behavior: Any) -> None:
        self._require_paused()
        self._living(module_id)
        tx = _Transaction(self)
        tx.modify(tx.edit(module_id), behavior, by=HUMAN)
        tx.edit(module_id).revision += 1
        tx.commit()

    def sleep(self, module_id: str) -> None:
        self._set_lifecycle(module_id, "alive", "sleeping", "module.slept")

    def wake(self, module_id: str) -> None:
        self._set_lifecycle(module_id, "sleeping", "alive", "module.woke")

    def terminate(self, module_id: str) -> None:
        self._require_paused()
        self._living(module_id)
        tx = _Transaction(self)
        tx.terminate(tx.edit(module_id), by=HUMAN)
        tx.edit(module_id).revision += 1
        tx.commit()

    def set_policy(self, key: str, value: Any) -> None:
        self._require_paused()
        if key not in self.system.policy:
            raise CMAError(f"policy: unknown key {key!r}")
        policy = model.check_policy({**self.system.policy, key: value})
        check_occupancy(self.system.modules.values(), policy)
        tx = _Transaction(self)
        tx.record("policy.changed", key=key, before=self.system.policy[key], after=value)
        tx.commit()
        self.system.policy = policy

    def set_status(self, status: str) -> None:
        """Used by the Runtime, which knows when the System is quiescent."""
        self.system.status = status
        if status in ("running", "paused"):
            tx = _Transaction(self)
            tx.record("system.resumed" if status == "running" else "system.paused")
            tx.commit()

    def note(self, kind: str, **fields: Any) -> None:
        tx = _Transaction(self)
        tx.record(kind, **fields)
        tx.commit()

    # --- Turns -------------------------------------------------------------

    def next_ready(self, after: str | None) -> str | None:
        """Round-robin over Modules that may start a Turn now."""
        exhausted = self.exhausted()
        if "max_events" in exhausted:
            return None
        ids = list(self.system.modules)
        start = ids.index(after) + 1 if after in self.system.modules else 0
        for module_id in ids[start:] + ids[:start]:
            m = self.system.modules[module_id]
            if m.lifecycle != "alive" or not m.mailbox or module_id in self.inflight:
                continue
            # The Event stays in the Mailbox: other Modules can still use the event budget.
            if m.behavior["type"] == "llm" and "max_llm_calls" in exhausted:
                continue
            return module_id
        return None

    def begin_turn(self, module_id: str, charge_llm: bool) -> Activation:
        """Reserve the first Event. It leaves the Mailbox only when the Turn finishes."""
        m = self.system.modules[module_id]
        event = m.mailbox[0]
        can = set(m.capabilities)
        boards = self.system.blackboards
        activation = Activation(
            module_id=m.id,
            revision=m.revision,
            event_id=event.id,
            behavior=copy.deepcopy(m.behavior),
            view=copy.deepcopy(
                {
                    "id": m.id,
                    "name": m.name,
                    "revision": m.revision,
                    "behavior": m.behavior,
                    "state": m.state,
                    "capabilities": m.capabilities,
                    "lineage": m.lineage,
                }
            ),
            event=copy.deepcopy(asdict(event)),
            context={
                "blackboards": copy.deepcopy(boards) if "blackboard.read" in can else {},
                "board_names": (
                    list(boards) if can & {"blackboard.read", "blackboard.append"} else []
                ),
                "modules": [
                    {"id": o.id, "name": o.name, "lifecycle": o.lifecycle}
                    for o in self.system.modules.values()
                    if o.lifecycle != "terminated"
                ],
                "operations": [c for c in m.capabilities if c != "blackboard.read"],
                "rule_handlers": sorted(self.handlers),
            },
        )
        self.inflight[module_id] = activation
        before = self.exhausted()
        self.system.usage["events_started"] += 1
        if charge_llm:
            self.system.usage["llm_calls_started"] += 1
        self.changes += 1
        for budget in self.exhausted():
            if budget not in before:
                self.note("budget.exhausted", budget=budget)
        return activation

    def commit_turn(self, activation: Activation, result: Any) -> None:
        """Apply the whole result, or raise and change nothing."""
        m = self.system.modules[activation.module_id]
        if (
            self.inflight.get(m.id) is not activation
            or m.lifecycle != "alive"
            or m.revision != activation.revision
            or not m.mailbox
            or m.mailbox[0].id != activation.event_id
        ):
            raise CMAError("turn: the Module changed while the handler was running")
        model.check_object(result, "result", ("state", "actions"))
        actions = result["actions"]
        if not isinstance(actions, list):
            raise CMAError("result: actions must be a list")
        if len(actions) > model.MAX_ACTIONS:
            raise CMAError(f"result: more than {model.MAX_ACTIONS} actions")

        tx = _Transaction(self)
        me = tx.edit(m.id)
        me.mailbox.pop(0)
        me.state = model.check_state(result["state"])
        actions = model.copy_json(actions, "actions", max_bytes=None)
        tx.record(
            "turn.committed",
            module=m.id,
            event=_event_brief(activation.event),
            state=_brief(me.state),
            actions=_brief(actions),
            **_raw(activation),
        )
        for index, action in enumerate(actions):
            try:
                self._apply(tx, me, action, last=index == len(actions) - 1)
            except CMAError as error:
                raise CMAError(f"action {index}: {error}") from None
        me.revision += 1
        tx.commit()
        del self.inflight[m.id]

    def fail_turn(self, activation: Activation, error: str) -> None:
        """Consume the Event, change nothing else, and keep the reason."""
        tx = _Transaction(self)
        tx.edit(activation.module_id).mailbox.pop(0)
        tx.record(
            "turn.failed",
            module=activation.module_id,
            event=_event_brief(activation.event),
            error=_text(error, 500),
            **_raw(activation),
        )
        tx.commit()
        del self.inflight[activation.module_id]

    def _apply(self, tx: _Transaction, me: Module, action: Any, last: bool) -> None:
        op = action.get("op") if isinstance(action, dict) else None
        if op == "blackboard.read" or op not in model.CAPABILITIES:
            raise CMAError(f"unknown op {str(op)[:80]!r}")
        if op not in me.capabilities:
            raise CMAError(f"{op}: permission denied")
        if op == "message.send":
            model.check_object(action, op, ("op", "target", "data"))
            tx.deliver(me.id, action["target"], action["data"])
        elif op == "blackboard.append":
            model.check_object(action, op, ("op", "board", "data"))
            tx.append(me.id, action["board"], action["data"])
        elif op == "module.create":
            model.check_object(action, op, ("op", "spec"))
            tx.create(action["spec"], creator=me)
        elif op == "module.clone":
            model.check_object(action, op, ("op", "source"), ("inherit_state", "overrides"))
            if action["source"] not in ("self", me.id):
                raise CMAError("module.clone: a Module can only clone itself")
            tx.clone(me, action.get("inherit_state", False), action.get("overrides", {}), by=me.id)
        elif op == "self.modify":
            model.check_object(action, op, ("op", "behavior"))
            tx.modify(me, action["behavior"], by=me.id)
        elif op == "self.sleep":
            model.check_object(action, op, ("op",))
            me.lifecycle = "sleeping"
            tx.record("module.slept", module=me.id, by=me.id)
        elif op == "self.terminate":
            model.check_object(action, op, ("op",))
            if not last:
                raise CMAError("self.terminate: must be the last action")
            tx.terminate(me, by=me.id)

    # --- checks --------------------------------------------------------------

    def _require_paused(self) -> None:
        if self.system.status != "paused":
            raise CMAError(f"the System is {self.system.status}; pause it first")

    def _require_board(self, name: Any) -> None:
        if not isinstance(name, str) or name not in self.system.blackboards:
            raise CMAError(f"unknown Blackboard {str(name)[:80]!r}")

    def _existing(self, module_id: Any) -> Module:
        if not isinstance(module_id, str) or module_id not in self.system.modules:
            raise CMAError(f"unknown Module {str(module_id)[:80]!r}")
        return self.system.modules[module_id]

    def _living(self, module_id: Any) -> Module:
        m = self._existing(module_id)
        if m.lifecycle == "terminated":
            raise CMAError(f"{m.id} is terminated")
        return m

    def _set_lifecycle(self, module_id: str, before: str, after: str, kind: str) -> None:
        self._require_paused()
        if self._living(module_id).lifecycle != before:
            raise CMAError(f"{module_id} is already {after}")
        tx = _Transaction(self)
        m = tx.edit(module_id)
        m.lifecycle = after
        m.revision += 1
        tx.record(kind, module=module_id, by=HUMAN)
        tx.commit()


class _Transaction:
    """Changes on copies. ``commit`` checks the totals, then publishes without failing."""

    def __init__(self, kernel: Kernel):
        self.kernel = kernel
        self.system = kernel.system
        self.touched: dict[str, Module] = {}
        self.entries: list[tuple[str, dict[str, Any]]] = []
        self.records: list[dict[str, Any]] = []
        self.counters = dict(self.system.counters)

    def edit(self, module_id: str) -> Module:
        if module_id not in self.touched:
            self.touched[module_id] = copy.deepcopy(self.system.modules[module_id])
        return self.touched[module_id]

    def record(self, kind: str, **fields: Any) -> None:
        self.counters["history"] += 1
        self.records.append(
            {
                "seq": self.counters["history"],
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "kind": kind,
                **fields,
            }
        )

    def deliver(self, source: str, target: Any, data: Any) -> str:
        # Resolved against the committed System: a Module born in this Turn cannot be
        # addressed yet, even by guessing its ID.
        self.kernel._living(target)
        m = self.edit(target)
        if len(m.mailbox) >= self.system.policy["max_mailbox"]:
            raise CMAError(f"the Mailbox of {target} is full")
        return self._enqueue(m, "message", source, model.copy_json(data, "message data"))

    def append(self, author: str, board: Any, data: Any) -> str:
        self.kernel._require_board(board)
        data = model.copy_json(data, "Blackboard data")
        entry_id = self._new_id("entry", "bentry")
        self.entries.append((board, {"id": entry_id, "author": author, "data": data}))
        return entry_id

    def create(self, spec: Any, creator: Module | None) -> str:
        model.check_object(spec, "spec", ("name", "behavior"), SPEC_OPTIONAL)
        capabilities = model.check_capabilities(spec.get("capabilities", []))
        if creator:
            _require_subset(capabilities, creator)
        return self._add(
            Module(
                id=self._new_id("module", "m"),
                name=model.check_name(spec["name"]),
                behavior=model.check_behavior(spec["behavior"], self.kernel.handlers),
                state=model.check_state(spec.get("state", {})),
                capabilities=capabilities,
                lineage=_child_lineage(creator),
            ),
            "module.created",
            by=creator.id if creator else HUMAN,
        )

    def clone(self, source: Module, inherit_state: Any, overrides: Any, by: str) -> str:
        if not isinstance(inherit_state, bool):
            raise CMAError("inherit_state: must be true or false")
        model.check_object(overrides, "overrides", (), OVERRIDES)
        capabilities = model.check_capabilities(overrides.get("capabilities", source.capabilities))
        _require_subset(capabilities, source)
        inherited = source.state if inherit_state else {}
        return self._add(
            Module(
                id=self._new_id("module", "m"),
                name=model.check_name(overrides.get("name", source.name)),
                behavior=model.check_behavior(
                    overrides.get("behavior", source.behavior), self.kernel.handlers
                ),
                state=model.check_state(overrides.get("state", inherited)),
                capabilities=capabilities,
                lineage=_child_lineage(source),
            ),
            "module.cloned",
            by=by,
        )

    def modify(self, m: Module, behavior: Any, by: str) -> None:
        before, m.behavior = m.behavior, model.check_behavior(behavior, self.kernel.handlers)
        self.record(
            "module.modified", module=m.id, by=by, before=_brief(before), after=_brief(m.behavior)
        )

    def terminate(self, m: Module, by: str) -> None:
        dropped, m.mailbox, m.lifecycle = m.mailbox, [], "terminated"
        self.record("module.terminated", module=m.id, by=by)
        if dropped:
            self.record(
                "event.dropped",
                module=m.id,
                reason="module terminated",
                events=_brief([_event_brief(asdict(e)) for e in dropped]),
            )

    def commit(self) -> None:
        kernel, system = self.kernel, self.system
        sizes = {i: _module_size(m) for i, m in self.touched.items()}
        entry_bytes = sum(len(model.encode(e)) for _, e in self.entries)
        old_total = sum(kernel._module_bytes.values()) + kernel._board_bytes
        new_total = (
            sum({**kernel._module_bytes, **sizes}.values()) + kernel._board_bytes + entry_bytes
        )
        # Shrinking is always allowed, so a failed Turn can still consume its Event.
        if new_total > model.MAX_CONTENT_BYTES and new_total > old_total:
            raise CMAError(f"the System would exceed {model.MAX_CONTENT_BYTES} bytes")
        if len(self.touched.keys() - system.modules.keys()) > 0:
            check_occupancy({**system.modules, **self.touched}.values(), system.policy)
        record_sizes = [len(model.encode(r)) for r in self.records]

        # Nothing below may fail.
        system.modules.update(self.touched)
        kernel._module_bytes.update(sizes)
        for board, entry in self.entries:
            system.blackboards[board].append(entry)
        kernel._board_bytes += entry_bytes
        system.counters = self.counters
        system.history.extend(self.records)
        kernel._history_bytes.extend(record_sizes)
        while (
            len(system.history) > model.MAX_HISTORY_ENTRIES
            or sum(kernel._history_bytes) > model.MAX_HISTORY_BYTES
        ):
            del system.history[0], kernel._history_bytes[0]
        kernel.changes += 1

    def _new_id(self, counter: str, prefix: str) -> str:
        self.counters[counter] += 1
        return model.make_id(prefix, self.counters[counter])

    def _enqueue(self, m: Module, kind: str, source: str, payload: Any) -> str:
        event = Event(self._new_id("event", "e"), kind, source, m.id, payload)
        m.mailbox.append(event)
        return event.id

    def _add(self, m: Module, kind: str, by: str) -> str:
        self.touched[m.id] = m
        self._enqueue(m, "birth", KERNEL, {"by": by})
        self.record(kind, module=m.id, name=m.name, by=by, lineage=dict(m.lineage))
        return m.id


def check_occupancy(modules: Any, policy: dict[str, Any]) -> None:
    living = [m for m in modules if m.lifecycle != "terminated"]
    if len(living) > policy["max_modules"]:
        raise CMAError(f"more than {policy['max_modules']} living Modules")
    if any(len(m.mailbox) > policy["max_mailbox"] for m in living):
        raise CMAError(f"a Mailbox holds more than {policy['max_mailbox']} Events")


def _require_subset(capabilities: list[str], parent: Module) -> None:
    extra = [c for c in capabilities if c not in parent.capabilities]
    if extra:
        raise CMAError(f"capabilities: {', '.join(extra)} exceeds those of {parent.id}")


def _child_lineage(parent: Module | None) -> dict[str, Any]:
    if parent is None:
        return {"parent_id": None, "generation": 0}
    return {"parent_id": parent.id, "generation": parent.lineage["generation"] + 1}


def _module_size(m: Module) -> int:
    return len(model.encode(m.to_dict()))


def _event_brief(event: dict[str, Any]) -> dict[str, Any]:
    return {k: event[k] for k in ("id", "type", "source")}


def _brief(value: Any, limit: int = 2048) -> Any:
    """History keeps small values as they are and large ones as a fingerprint."""
    data = model.encode(value)
    if len(data) <= limit:
        return copy.deepcopy(value)
    return {"omitted_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _raw(activation: Activation) -> dict[str, Any]:
    if activation.raw_response is None:
        return {}
    return {"llm_raw": _text(activation.raw_response, 8192)}


def _text(value: str, limit: int) -> str:
    """Handler output can hold lone surrogates, which would make the record unsaveable."""
    return value[:limit].encode("utf-8", "replace").decode()
