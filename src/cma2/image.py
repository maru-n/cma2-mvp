"""Starting points of a System (seed, Image) and the atomic snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import model
from .behavior import RULES, Handler
from .errors import CMAError
from .kernel import Kernel, check_occupancy
from .model import HUMAN, KERNEL, Event, Module, System


def new_system(
    name: str = "untitled",
    blackboards: Any = ("public",),
    policy: Any = None,
    handlers: Mapping[str, Handler] = RULES,
) -> Kernel:
    boards = [model.check_name(b, "Blackboard name") for b in blackboards]
    if len(set(boards)) != len(boards):
        raise CMAError("blackboards: duplicate name")
    system = System(
        system_id=_new_system_id(),
        name=model.check_name(name),
        blackboards={b: [] for b in boards},
        policy=model.check_policy({**model.DEFAULT_POLICY, **(policy or {})}),
    )
    return Kernel(system, handlers)


def load_seed(path: str | Path, handlers: Mapping[str, Handler] = RULES) -> Kernel:
    """Build a new, paused System. The seed is not consulted again afterwards."""
    seed = model.parse_json(read_file(path), "seed")
    model.check_object(seed, "seed", ("name",), ("blackboards", "modules", "policy"))
    for key, kind in (("blackboards", list), ("modules", list), ("policy", dict)):
        if key in seed and not isinstance(seed[key], kind):
            raise CMAError(f"seed: {key} has the wrong type")
    kernel = new_system(
        seed["name"], seed.get("blackboards", ["public"]), seed.get("policy"), handlers
    )
    for index, spec in enumerate(seed.get("modules", [])):
        try:
            kernel.create(spec)
        except CMAError as error:
            raise CMAError(f"seed module {index}: {error}") from None
    kernel.changes = 0
    return kernel


def snapshot(kernel: Kernel, path: str | Path, overwrite: bool = False) -> None:
    """Write the paused System to ``path`` in one step, or leave ``path`` as it was."""
    if kernel.system.status != "paused" or kernel.inflight:
        raise CMAError(f"the System is {kernel.system.status}; pause it before a snapshot")
    path = Path(path)
    document = kernel.system.to_dict()
    data = json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2).encode() + b"\n"
    if parse_image(data, kernel.handlers).to_dict() != document:
        raise CMAError("snapshot: the Image does not reproduce the System")
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if overwrite:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)  # unlike replace, fails if the path exists
        finally:
            Path(temporary).unlink(missing_ok=True)
    except FileExistsError:
        raise CMAError(f"{path} already exists; use --overwrite to replace it") from None
    except OSError as error:
        raise CMAError(f"cannot write {path}: {error.strerror}") from None


def restore(path: str | Path, handlers: Mapping[str, Handler] = RULES) -> Kernel:
    """Reopen the same System, paused. No Event is added or replayed."""
    return Kernel(parse_image(read_file(path), handlers), handlers)


def fork(path: str | Path, handlers: Mapping[str, Handler] = RULES) -> Kernel:
    """Open an Image as a new System. Module IDs, usage and history carry over."""
    data = read_file(path)
    system = parse_image(data, handlers)
    system.origin = {
        "system_id": system.system_id,
        "image": Path(path).name,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    system.system_id = _new_system_id()
    kernel = Kernel(system, handlers)
    kernel.note("system.forked", origin=dict(system.origin), system_id=system.system_id)
    kernel.changes = 0
    return kernel


# --- Image validation --------------------------------------------------------


def parse_image(data: bytes, handlers: Mapping[str, Handler]) -> System:
    """Turn untrusted bytes into a System that satisfies every Kernel invariant."""
    raw = model.parse_json(data, "Image")
    if not isinstance(raw, dict):
        raise CMAError("Image: must be an object")
    for key, expected in (
        ("schema_version", model.SCHEMA_VERSION),
        ("runtime_version", model.RUNTIME_VERSION),
    ):
        if raw.get(key) != expected or isinstance(raw.get(key), bool):
            raise CMAError(f"Image: unsupported {key} (this runtime needs {expected!r})")
    fields = tuple(System.__dataclass_fields__)
    model.check_object(raw, "Image", ("schema_version", "runtime_version", *fields))
    raw = model.copy_json(raw, "Image", max_bytes=None)
    try:
        return _build_system({k: raw[k] for k in fields}, handlers)
    except CMAError as error:
        raise CMAError(f"Image: {error}") from None


def _build_system(raw: dict[str, Any], handlers: Mapping[str, Handler]) -> System:
    model.check_name(raw["system_id"], "system_id")
    model.check_name(raw["name"])
    if raw["status"] != "paused":
        raise CMAError("status must be 'paused'")
    if raw["origin"] is not None:
        model.check_object(raw["origin"], "origin", ("system_id", "image", "sha256"))
    model.check_policy(raw["policy"])
    _check_counts(raw["usage"], "usage", ("events_started", "llm_calls_started"))
    _check_counts(raw["counters"], "counters", ("module", "event", "entry", "history"))
    for key in ("modules", "blackboards"):
        if not isinstance(raw[key], dict):
            raise CMAError(f"{key}: must be an object")

    counters = raw["counters"]
    modules: dict[str, Module] = {}
    for module_id, record in raw["modules"].items():
        try:
            modules[module_id] = _build_module(module_id, record, handlers)
        except CMAError as error:
            raise CMAError(f"module {module_id[:80]}: {error}") from None
        _check_issued(module_id, "m", counters["module"])
    seen: set[str] = set()
    for m in modules.values():
        _check_lineage(m, modules)
        for event in m.mailbox:
            _check_issued(event.id, "e", counters["event"], seen)
            known = event.source in modules or event.source == HUMAN
            if (event.source != KERNEL) if event.type == "birth" else not known:
                raise CMAError(f"event {event.id}: invalid source")
    check_occupancy(modules.values(), raw["policy"])

    for name, entries in raw["blackboards"].items():
        model.check_name(name, "Blackboard name")
        if not isinstance(entries, list):
            raise CMAError(f"Blackboard {name}: must be a list")
        for entry in entries:
            model.check_object(entry, "Blackboard entry", ("id", "author", "data"))
            _check_issued(entry["id"], "bentry", counters["entry"], seen)
            if entry["author"] != HUMAN and entry["author"] not in modules:
                raise CMAError(f"{entry['id']}: unknown author")
            model.copy_json(entry["data"], "Blackboard data")
    _check_history(raw["history"], counters["history"])

    system = System(**{**raw, "modules": modules})
    content = sum(len(model.encode(m.to_dict())) for m in modules.values())
    content += sum(len(model.encode(e)) for es in system.blackboards.values() for e in es)
    if content > model.MAX_CONTENT_BYTES:
        raise CMAError(f"content exceeds {model.MAX_CONTENT_BYTES} bytes")
    return system


def _build_module(module_id: str, record: Any, handlers: Mapping[str, Handler]) -> Module:
    model.check_object(record, "record", tuple(Module.__dataclass_fields__))
    if record["id"] != module_id:
        raise CMAError("the ID does not match its key")
    if not model.is_count(record["revision"]):
        raise CMAError("invalid revision")
    if record["lifecycle"] not in model.LIFECYCLES:
        raise CMAError("invalid lifecycle")
    if not isinstance(record["mailbox"], list):
        raise CMAError("mailbox: must be a list")
    if record["lifecycle"] == "terminated" and record["mailbox"]:
        raise CMAError("a terminated Module cannot hold Events")
    mailbox = []
    for raw in record["mailbox"]:
        model.check_object(raw, "event", tuple(Event.__dataclass_fields__))
        if raw["type"] not in model.EVENT_TYPES:
            raise CMAError("event: unknown type")
        if raw["target"] != module_id:
            raise CMAError("event: the target is not the owner of the Mailbox")
        if not isinstance(raw["source"], str):
            raise CMAError("event: invalid source")
        mailbox.append(Event(**{**raw, "payload": model.copy_json(raw["payload"], "payload")}))
    if [e.type for e in mailbox[1:]].count("birth"):
        raise CMAError("a birth Event can only come first")
    return Module(
        id=module_id,
        name=model.check_name(record["name"]),
        revision=record["revision"],
        behavior=model.check_behavior(record["behavior"], handlers),
        state=model.check_state(record["state"]),
        capabilities=model.check_capabilities(record["capabilities"]),
        lifecycle=record["lifecycle"],
        lineage=record["lineage"],
        mailbox=mailbox,
    )


def _check_lineage(m: Module, modules: dict[str, Module]) -> None:
    lineage = model.check_object(m.lineage, f"{m.id} lineage", ("parent_id", "generation"))
    parent_id, generation = lineage["parent_id"], lineage["generation"]
    expected: Any = 0
    if parent_id is not None:
        if not isinstance(parent_id, str) or parent_id not in modules or parent_id == m.id:
            raise CMAError(f"{m.id} lineage: unknown parent")
        parent = modules[parent_id]
        if model.id_number(parent_id, "m") >= model.id_number(m.id, "m"):
            raise CMAError(f"{m.id} lineage: the parent is younger than the child")
        if not set(m.capabilities) <= set(parent.capabilities):
            raise CMAError(f"{m.id}: capabilities exceed those of its parent")
        raw = parent.lineage.get("generation") if isinstance(parent.lineage, dict) else None
        expected = raw + 1 if model.is_count(raw) else None
    if not model.is_count(generation) or generation != expected:
        raise CMAError(f"{m.id} lineage: wrong generation")


def _check_issued(value: Any, prefix: str, last: int, seen: set[str] | None = None) -> None:
    if model.id_number(value, prefix) > last:
        raise CMAError(f"{value} is newer than the ID counter")
    if seen is not None:
        if value in seen:
            raise CMAError(f"duplicate ID {value}")
        seen.add(value)


def _check_counts(value: Any, what: str, keys: tuple[str, ...]) -> None:
    model.check_object(value, what, keys)
    if not all(model.is_count(v) for v in value.values()):
        raise CMAError(f"{what}: must be non-negative integers")


def _check_history(history: Any, last: int) -> None:
    if not isinstance(history, list) or len(history) > model.MAX_HISTORY_ENTRIES:
        raise CMAError("history: invalid length")
    previous = 0
    for entry in history:
        if not isinstance(entry, dict) or not {"seq", "time", "kind"} <= entry.keys():
            raise CMAError("history: invalid entry")
        if not model.is_count(entry["seq"]) or not previous < entry["seq"] <= last:
            raise CMAError("history: out of order")
        if not isinstance(entry["kind"], str) or not isinstance(entry["time"], str):
            raise CMAError("history: invalid entry")
        previous = entry["seq"]
    if sum(len(model.encode(h)) for h in history) > model.MAX_HISTORY_BYTES:
        raise CMAError(f"history: exceeds {model.MAX_HISTORY_BYTES} bytes")


def _new_system_id() -> str:
    return f"s-{uuid.uuid4().hex}"


def read_file(path: str | Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as error:
        raise CMAError(f"cannot read {path}: {error.strerror}") from None
