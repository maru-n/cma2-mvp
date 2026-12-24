"""JSON-compatible records (Module / Event / System) and the validation of plain data.

Nothing here knows about scheduling or permissions; see kernel.py for the rules.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .errors import CMAError

SCHEMA_VERSION = 1
# Identifies the rule handler implementations an Image depends on, not only this file format.
RUNTIME_VERSION = "0.1"

CAPABILITIES = (
    "message.send",
    "blackboard.read",
    "blackboard.append",
    "module.create",
    "module.clone",
    "self.modify",
    "self.sleep",
    "self.terminate",
)
LIFECYCLES = ("alive", "sleeping", "terminated")
EVENT_TYPES = ("birth", "message")
MODEL_ALIASES = ("default",)

KERNEL = "kernel"
HUMAN = "human"

DEFAULT_POLICY: dict[str, Any] = {
    "max_modules": 32,
    "max_active": 4,
    "max_events": 200,
    "max_mailbox": 64,
    "max_llm_calls": 20,
    "turn_timeout_s": 60,
}

KIB = 1024
MAX_ITEM_BYTES = 64 * KIB  # one state, payload, behavior or Blackboard entry
# Modules + Blackboards. Together with the history cap, a System stays within 16 MiB.
MAX_CONTENT_BYTES = 12 * KIB * KIB
MAX_HISTORY_BYTES = 4 * KIB * KIB
MAX_HISTORY_ENTRIES = 2000
MAX_ACTIONS = 64
MAX_DEPTH = 64
MAX_NAME_CHARS = 200


@dataclass
class Event:
    id: str
    type: str
    source: str
    target: str
    payload: Any


@dataclass
class Module:
    id: str
    name: str
    behavior: dict[str, Any]
    state: dict[str, Any]
    capabilities: list[str]
    lineage: dict[str, Any]
    revision: int = 0
    lifecycle: str = "alive"
    mailbox: list[Event] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class System:
    system_id: str
    name: str
    origin: dict[str, Any] | None = None
    status: str = "paused"
    modules: dict[str, Module] = field(default_factory=dict)
    blackboards: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))
    usage: dict[str, int] = field(
        default_factory=lambda: {"events_started": 0, "llm_calls_started": 0}
    )
    # Last issued number per kind. Persisted so that an ID is never reused.
    counters: dict[str, int] = field(
        default_factory=lambda: {"module": 0, "event": 0, "entry": 0, "history": 0}
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "runtime_version": RUNTIME_VERSION,
            **asdict(self),
        }


# --- plain JSON data -------------------------------------------------------


def encode(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def copy_json(value: Any, what: str, max_bytes: int | None = MAX_ITEM_BYTES) -> Any:
    """Return an independent copy of ``value``, refusing anything JSON cannot represent."""

    def walk(v: Any, depth: int) -> Any:
        if depth > MAX_DEPTH:
            raise CMAError(f"{what}: nested deeper than {MAX_DEPTH} levels")
        if v is None or isinstance(v, (str, bool, int)):
            return v
        if isinstance(v, float):
            if not math.isfinite(v):
                raise CMAError(f"{what}: NaN and Infinity are not allowed")
            return v
        if isinstance(v, list):
            return [walk(x, depth + 1) for x in v]
        if isinstance(v, dict):
            if not all(isinstance(k, str) for k in v):
                raise CMAError(f"{what}: object keys must be strings")
            return {k: walk(x, depth + 1) for k, x in v.items()}
        raise CMAError(f"{what}: {type(v).__name__} is not JSON-compatible")

    result = walk(value, 0)
    try:
        size = len(encode(result))
    except ValueError:  # lone surrogates, integers too long to print
        raise CMAError(f"{what}: cannot be encoded as UTF-8 JSON") from None
    if max_bytes is not None and size > max_bytes:
        raise CMAError(f"{what}: {size} bytes exceeds the limit of {max_bytes}")
    return result


def parse_json(text: str | bytes, what: str) -> Any:
    """Strict JSON: duplicate keys (which would silently drop a Module) and NaN are refused."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        if len(result) != len(items):
            raise CMAError(f"{what}: duplicate object key")
        return result

    def constant(name: str) -> Any:
        raise CMAError(f"{what}: {name} is not allowed")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        raise CMAError(f"{what}: not valid JSON") from None


def check_object(
    value: Any, what: str, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CMAError(f"{what}: must be an object")
    missing = [k for k in required if k not in value]
    if missing:
        raise CMAError(f"{what}: missing {', '.join(missing)}")
    unknown = [str(k)[:80] for k in value if k not in required and k not in optional]
    if unknown:
        raise CMAError(f"{what}: unknown field {', '.join(unknown[:5])}")
    return value


# --- field rules -----------------------------------------------------------


def check_name(value: Any, what: str = "name") -> str:
    # Names are printed in the Shell, so control characters are not accepted.
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_NAME_CHARS
        or not value.isprintable()
    ):
        raise CMAError(
            f"{what}: must be a printable, non-empty string of at most {MAX_NAME_CHARS} characters"
        )
    return value


def check_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CMAError("state: must be an object")
    return copy_json(value, "state")


def check_behavior(value: Any, handlers: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CMAError("behavior: must be an object")
    kind = value.get("type")
    if kind == "rule":
        check_object(value, "behavior", ("type", "handler"), ("config",))
        if not isinstance(value["handler"], str) or value["handler"] not in handlers:
            raise CMAError(f"behavior: unknown rule handler {str(value['handler'])[:80]!r}")
        result = {"type": "rule", "handler": value["handler"], "config": value.get("config", {})}
        if not isinstance(result["config"], dict):
            raise CMAError("behavior: config must be an object")
    elif kind == "llm":
        check_object(value, "behavior", ("type", "prompt"), ("model",))
        if not isinstance(value["prompt"], str) or not value["prompt"].strip():
            raise CMAError("behavior: prompt must be a non-empty string")
        result = {"type": "llm", "prompt": value["prompt"], "model": value.get("model", "default")}
        if result["model"] not in MODEL_ALIASES:
            raise CMAError(f"behavior: unknown model alias {str(result['model'])[:80]!r}")
    else:
        raise CMAError("behavior: type must be 'rule' or 'llm'")
    return copy_json(result, "behavior")


def check_capabilities(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
        raise CMAError("capabilities: must be a list of strings")
    unknown = [c[:80] for c in value if c not in CAPABILITIES]
    if unknown:
        raise CMAError(f"capabilities: unknown {', '.join(unknown[:5])}")
    if len(set(value)) != len(value):
        raise CMAError("capabilities: duplicate entry")
    return list(value)


def is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def check_policy(value: Any) -> dict[str, Any]:
    check_object(value, "policy", tuple(DEFAULT_POLICY))
    for key, v in value.items():
        if key == "turn_timeout_s":
            ok = (
                isinstance(v, (int, float))
                and not isinstance(v, bool)
                and 0 < v <= 3600  # also refuses NaN
            )
        else:
            minimum = 0 if key in ("max_events", "max_llm_calls") else 1
            ok = is_count(v) and minimum <= v <= 1_000_000
        if not ok:
            raise CMAError(f"policy: invalid value for {key}")
    return dict(value)


def id_number(value: Any, prefix: str) -> int:
    """The number in a Kernel-issued ID such as ``m-001``."""
    match = re.fullmatch(re.escape(prefix) + r"-([0-9]{3,18})", value) if isinstance(value, str) else None
    if not match or make_id(prefix, int(match[1])) != value:
        raise CMAError(f"invalid {prefix}- ID")
    return int(match[1])


def make_id(prefix: str, number: int) -> str:
    return f"{prefix}-{number:03d}"
