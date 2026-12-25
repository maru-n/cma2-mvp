"""Rules of the self-replication demo: organisms whose inherited color adapts to a climate.

An organism carries its genome, one color, in its own Behavior. To reproduce it clones itself
with a slightly different color. Nothing here computes a fitness ranking: an organism that
resembles the climate only gathers energy faster, so it fills the free places first.
"""

from __future__ import annotations

import asyncio
import colorsys
import random
import re
from collections import Counter
from typing import Any

from .errors import CMAError

BOARD = "climate"
BIRTH_COST = 2.0


async def climate(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Publish the color of the environment, at birth and whenever a Message brings a new one."""
    if event["type"] == "birth":
        color = module["behavior"]["config"].get("color", "#d94a3a")
    else:
        color = event["payload"].get("color") if isinstance(event["payload"], dict) else None
    _hue(color)
    return {
        "state": {"color": color},
        "actions": [{"op": "blackboard.append", "board": BOARD, "data": {"color": color}}],
    }


async def organism(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Live one step: gather energy, perhaps reproduce, and die of old age.

    Messages to itself keep it going; Messages from others are ignored.
    """
    behavior, state = module["behavior"], module["state"]
    config = behavior["config"]
    step = {"op": "message.send", "target": module["id"], "data": {"step": True}}
    if event["type"] == "birth":
        return {"state": {"color": config["color"], "age": 0, "energy": 0.0}, "actions": [step]}
    if event["source"] != module["id"]:
        return {"state": state, "actions": []}

    await asyncio.sleep(config.get("pace_s", 1.0) * random.uniform(0.7, 1.3))
    climates = context["blackboards"].get(BOARD)
    likeness = _likeness(config["color"], climates[-1]["data"]["color"]) if climates else 0.0
    state["age"] += 1
    state["likeness"] = round(likeness, 2)
    state["energy"] = round(state["energy"] + 0.4 + likeness**2, 2)

    actions = []
    living = sum(m["name"].startswith("#") for m in context["modules"])
    if state["energy"] >= BIRTH_COST and living < config.get("capacity", 16):
        state["energy"] = round(state["energy"] - BIRTH_COST, 2)
        color = _mutate(config["color"], config.get("mutation_deg", 20))
        overrides = {"name": color, "behavior": {**behavior, "config": {**config, "color": color}}}
        actions.append(
            {"op": "module.clone", "source": "self", "inherit_state": False, "overrides": overrides}
        )
    old = state["age"] >= config.get("lifespan", 6)
    actions.append({"op": "self.terminate"} if old else step)
    return {"state": state, "actions": actions}


async def census(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Draw the population over time: one column per count, the climate above it.

    It sees only what every Module can see, the names of the others.
    """
    config, state = module["behavior"]["config"], module["state"]
    step = {"op": "message.send", "target": module["id"], "data": {"step": True}}
    if event["type"] == "birth":
        return {"state": {"columns": []}, "actions": [step]}
    if event["source"] != module["id"]:
        return {"state": state, "actions": []}
    await asyncio.sleep(config.get("pace_s", 2.0))
    # Similar hues share a band, which also keeps the drawing small.
    bands = Counter(round(_hue(m["name"]) * 24) % 24 for m in context["modules"] if m["name"].startswith("#"))
    climates = context["blackboards"].get(BOARD)
    now = climates[-1]["data"]["color"] if climates else "#888888"
    columns = [*state["columns"], {"climate": now, "bands": [[b, n] for b, n in sorted(bands.items())]}][-60:]
    items = []
    for x, column in enumerate(columns):
        items.append({"type": "rect", "x": x, "y": 0, "w": 1, "h": 3, "color": column["climate"]})
        y = 36
        for band, count in column["bands"]:
            y -= count
            items.append({"type": "rect", "x": x, "y": y, "w": 1, "h": count, "color": _color(band / 24)})
    state = {"columns": columns, "living": sum(bands.values()), "scene": {"size": [60, 36], "items": items}}
    return {"state": state, "actions": [step] if bands else []}


def _hue(color: Any) -> float:
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise CMAError('color: must look like "#3a7bd5"')
    red, green, blue = (int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return colorsys.rgb_to_hls(red, green, blue)[0]


def _likeness(a: str, b: str) -> float:
    """1 for the same hue, 0 for the opposite one."""
    distance = abs(_hue(a) - _hue(b))
    return 1 - 2 * min(distance, 1 - distance)


def _mutate(color: str, degrees: float) -> str:
    hue = (_hue(color) + random.gauss(0, degrees) / 360) % 1
    return _color(hue)


def _color(hue: float) -> str:
    return "#" + "".join(f"{round(c * 255):02x}" for c in colorsys.hls_to_rgb(hue, 0.54, 0.67))


RULES = {"climate": climate, "organism": organism, "census": census}
