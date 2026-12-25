"""Rules of the robot demo: a simulated room, and a mind made of three Modules.

    World --reading--> Perception --percept--> Action --motor--> World
                           |                   ^    |
                           +--what is new--> Think <+ arrived / stuck

Each runs at its own speed. Think is slow; Action keeps the robot safe and moving meanwhile.
No Module sees another's State. Only World knows where things really are.

Lengths are in meters and angles in radians. y points down, as on a screen, so a positive
turn is to the right.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

RADIUS = 0.25  # of the robot
REACH = 0.4  # a target this close is collected
VIEW = 3.0  # range of the sensor
RAYS = [math.radians(d) for d in range(-120, 121, 10)]
MAX_SPEED = 0.2  # per tick
MAX_TURN = 0.45
WATCHDOG_TICKS = 4  # the robot stops when no motor command arrives for so long
STUCK_TICKS = 150
DETOUR_TICKS = 40
CLEAR = 0.6  # a direction with this much room is worth taking

BLUE, RED, GRAY, GREEN = "#3f7fd0", "#d9553f", "#8b979e", "#3f9d6b"


def _send(context: dict, name: str, data: Any, awake: bool = False) -> list[dict[str, Any]]:
    """A Message to the first Module of this name, or nothing if there is none."""
    for m in context["modules"]:
        if m["name"] == name and (m["lifecycle"] == "alive" or not awake):
            return [{"op": "message.send", "target": m["id"], "data": data}]
    return []


def _data(event: dict) -> dict[str, Any]:
    return event["payload"] if event["type"] == "message" and isinstance(event["payload"], dict) else {}


def _wrap(angle: float) -> float:
    return math.remainder(angle, math.tau)


def _round(values: Any) -> list[float]:
    return [round(v, 3) for v in values]


# --- World ---------------------------------------------------------------------


async def robot_world(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """The room and the body. One tick moves the robot and sends one sensor reading."""
    config, state, data = module["behavior"]["config"], module["state"], _data(event)
    state.setdefault("pose", [*config["start"], 0.0])
    state.setdefault("targets", config["targets"])
    state.setdefault("collected", [])
    state.setdefault("trail", [])
    state.setdefault("motor", [0.0, 0.0])
    state.setdefault("motor_age", 0)
    actions: list[dict[str, Any]] = []
    noise = False

    if "tick" in data and event["source"] == module["id"]:
        if state["parked"]:
            state["ticking"] = False
        else:
            await asyncio.sleep(config.get("pace_s", 0.25))
            _move(state, config)
            actions += _send(context, "Perception", _reading(state, config), awake=True)
            actions += _tick(module)
    else:
        if "motor" in data:
            state["motor"], state["motor_age"] = _round(data["motor"][:2]), 0
        if "target" in data:  # from a human
            state["targets"].append(_round(data["target"][:2]))
            noise = True
        state["parked"] = "park" in data
        if not state["parked"] and not state.get("ticking"):
            state["ticking"] = True
            actions += _tick(module)
        if noise:
            reading = {**_reading(state, config), "noise": True}
            actions += _send(context, "Perception", reading, awake=True)
    state["scene"] = _world_scene(state, config)
    return {"state": state, "actions": actions}


def _tick(module: dict) -> list[dict[str, Any]]:
    return [{"op": "message.send", "target": module["id"], "data": {"tick": True}}]


def _free(x: float, y: float, config: dict, margin: float) -> bool:
    width, height = config["size"]
    if not (margin <= x <= width - margin and margin <= y <= height - margin):
        return False
    for ox, oy, w, h in config["obstacles"]:
        dx, dy = x - min(max(x, ox), ox + w), y - min(max(y, oy), oy + h)
        if math.hypot(dx, dy) <= margin:
            return False
    return True


def _move(state: dict, config: dict) -> None:
    state["motor_age"] += 1
    if state["motor_age"] > WATCHDOG_TICKS:
        state["motor"] = [0.0, 0.0]
    speed, turn = state["motor"]
    speed = min(max(speed, 0.0), MAX_SPEED)
    x, y, heading = state["pose"]
    heading += min(max(turn, -MAX_TURN), MAX_TURN)  # not wrapped, so that a drawing can turn smoothly
    nx, ny = x + speed * math.cos(heading), y + speed * math.sin(heading)
    for px, py in ((nx, ny), (nx, y), (x, ny)):  # slide along whatever is touched
        if _free(px, py, config, RADIUS):
            x, y = px, py
            break
    state["pose"] = _round((x, y, heading))
    state["trail"] = [*state["trail"], _round((x, y))][-120:]
    for target in [t for t in state["targets"] if math.dist(t, (x, y)) <= REACH]:
        state["targets"].remove(target)
        state["collected"].append(target)


def _ray(x: float, y: float, angle: float, limit: float, config: dict) -> float:
    step, distance = 0.05, 0.0
    while distance < limit:
        distance += step
        if not _free(x + distance * math.cos(angle), y + distance * math.sin(angle), config, 0.0):
            break
    return round(min(distance, limit), 2)


def _reading(state: dict, config: dict) -> dict[str, Any]:
    """What a real robot could know: odometry, ranges, and the bearings of visible targets."""
    x, y, heading = state["pose"]
    blobs = []
    for tx, ty in state["targets"]:
        distance = math.dist((x, y), (tx, ty))
        bearing = _wrap(math.atan2(ty - y, tx - x) - heading)
        if distance <= VIEW and abs(bearing) <= math.pi / 2:
            if _ray(x, y, heading + bearing, distance, config) >= distance - 0.06:
                blobs.append(_round((bearing, distance)))
    return {
        "odometry": state["pose"],
        "ranges": [_ray(x, y, heading + a, VIEW, config) for a in RAYS],
        "blobs": blobs,
        "gripper": len(state["collected"]),
    }


# --- Perception ------------------------------------------------------------------


async def robot_perception(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Turn a raw reading into a percept for Action, and tell Think only what is new."""
    state, reading = module["state"], _data(event)
    state.setdefault("seen", [])
    if "ranges" not in reading:
        return {"state": state, "actions": []}
    x, y, heading = pose = reading["odometry"]
    objects = [
        _round((x + d * math.cos(heading + b), y + d * math.sin(heading + b)))
        for b, d in reading["blobs"]
    ]
    news: dict[str, Any] = {}
    fresh = [o for o in objects if all(math.dist(o, s) > REACH for s in state["seen"])]
    if fresh:
        news["found"] = fresh
        state["seen"] += fresh
    if reading["gripper"] > state.get("gripper", 0):
        news["collected"] = _round((x, y))
        state["seen"] = [s for s in state["seen"] if math.dist(s, (x, y)) > 2 * REACH]
    state["gripper"] = reading["gripper"]
    if reading.get("noise"):
        news["noise"] = True

    actions = _send(context, "Action", {"percept": {"pose": pose, "ranges": reading["ranges"]}}, awake=True)
    if news:
        actions += _send(context, "Think", {**news, "pose": pose})
    state["scene"] = _perception_scene(reading)
    return {"state": state, "actions": actions}


# --- Think -----------------------------------------------------------------------


async def robot_think(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Decide where to go: a remembered target, else the next place to look, else home."""
    config, state, data = module["behavior"]["config"], module["state"], _data(event)
    home = config["home"]
    if event["type"] == "birth":
        state.update(known=[], to_visit=config["places"], goal=None, pose=[*home, 0.0], reason="")
    await asyncio.sleep(config.get("pace_s", 1.0))
    state["pose"] = data.get("pose", state["pose"])
    thought = ""

    if "found" in data:
        state["known"] += data["found"]
        thought = f"的を{len(data['found'])}個見つけた。"
    if "collected" in data:
        state["known"] = [k for k in state["known"] if math.dist(k, data["collected"]) > 2 * REACH]
        thought += "的を拾った。"
    if "noise" in data:
        state["to_visit"] = config["places"]
        thought += "物音がした。もう一度見て回る。"
    if "go" in data:  # from a human
        state["to_visit"] = [_round(data["go"][:2]), *state["to_visit"]]
        state["known"], state["goal"] = [], None
        thought += "人間に行き先を頼まれた。"
    for key, text in (("arrived", ""), ("stuck", "たどり着けないので、あきらめる。")):
        if key in data:
            state["known"] = [k for k in state["known"] if k != data[key]]
            state["to_visit"] = [p for p in state["to_visit"] if p != data[key]]
            thought += text

    if state["known"]:
        goal = min(state["known"], key=lambda k: math.dist(k, state["pose"][:2]))
        reason = f"的 {_place(goal)} を取りに行く。"
    elif state["to_visit"]:
        goal = state["to_visit"][0]
        reason = f"{_place(goal)} を見に行く。"
    elif "stuck" in data and data["stuck"] == home:
        goal, reason = None, "戻れないので、ここで次の物音を待つ。"
    elif math.dist(home, state["pose"][:2]) > REACH:
        goal, reason = home, "もう探す所がない。出発点に戻る。"
    else:
        goal, reason = None, "終わり。次の物音を待つ。"
    if goal != state["goal"] or reason != state["reason"] or event["type"] == "birth":
        thought += reason
    state.update(reason=reason)

    actions = []
    if goal != state["goal"] or "arrived" in data or "stuck" in data or event["type"] == "birth":
        actions += _send(context, "Action", {"goal": goal})
    state["goal"] = goal
    if thought:
        actions.append({"op": "blackboard.append", "board": "thoughts", "data": {"text": thought}})
    state["scene"] = _think_scene(state, config)
    return {"state": state, "actions": actions}


def _place(point: list[float]) -> str:
    return f"({point[0]:.1f}, {point[1]:.1f})"


# --- Action -----------------------------------------------------------------------


async def robot_action(module: dict, event: dict, context: dict) -> dict[str, Any]:
    """Steer towards the goal through the clearest direction, without knowing why."""
    state, data = module["state"], _data(event)
    state.setdefault("goal", None)
    actions: list[dict[str, Any]] = []
    if "goal" in data:
        state.update(goal=data["goal"], best=None, waited=0, side=0, blocked_at=0.0)
        if data["goal"] is None:
            actions += _send(context, "World", {"park": True})
        else:
            actions += _send(context, "World", {"motor": [0.0, 0.0]})  # wakes a parked World
    if "percept" not in data or state["goal"] is None:
        return {"state": state, "actions": actions}

    percept, goal = data["percept"], state["goal"]
    x, y, heading = percept["pose"]
    distance = math.dist((x, y), goal)
    if state["best"] is None or distance < state["best"] - 0.1:
        state["best"], state["waited"] = distance, 0
    else:
        state["waited"] += 1
    outcome = "arrived" if distance <= REACH * 0.8 else "stuck" if state["waited"] > STUCK_TICKS else None
    if outcome:
        actions += _send(context, "World", {"motor": [0.0, 0.0]}, awake=True)
        actions += _send(context, "Think", {outcome: goal, "pose": percept["pose"]})
        state["goal"] = None
        return {"state": state, "actions": actions}

    bearing = _wrap(math.atan2(goal[1] - y, goal[0] - x) - heading)
    ranges = percept["ranges"]
    direct = _room(bearing, ranges)
    if direct >= distance - RADIUS or (
        direct >= CLEAR and (state["side"] == 0 or distance < state["blocked_at"] - 0.2)
    ):
        state["side"] = 0
        angle = bearing
    else:
        # Go around with the obstacle always on the same side, or it would dither in front of it.
        clear = [a for a in RAYS if _room(a, ranges) >= CLEAR]
        if state["side"] == 0:
            nearest = min(clear, key=lambda a: abs(a - bearing), default=bearing)
            state["side"], state["blocked_at"] = 1 if nearest >= bearing else -1, distance
            state["detour"] = 0
        state["detour"] += 1
        if state["detour"] > DETOUR_TICKS:  # a dead end: try the other way around
            state["side"], state["detour"] = -state["side"], 0
        side = state["side"]
        angle = min((a * side for a in clear if a * side > bearing * side), default=math.pi) * side
    turn = min(max(angle, -MAX_TURN), MAX_TURN)
    speed = min(MAX_SPEED * max(0.0, math.cos(angle)), max(0.0, _room(turn, ranges)))
    actions += _send(context, "World", {"motor": _round((speed, turn))}, awake=True)
    return {"state": state, "actions": actions}


def _room(angle: float, ranges: list[float]) -> float:
    """How far the whole body could move in this direction before it touches something seen."""
    body, room = RADIUS + 0.08, VIEW
    for ray, distance in zip(RAYS, ranges):
        ahead, aside = distance * math.cos(ray - angle), distance * math.sin(ray - angle)
        if distance < VIEW and ahead > 0 and abs(aside) < body:
            room = min(room, ahead - math.sqrt(body**2 - aside**2))
    return room


# --- drawings: "scene" in a State is shown by the GUI ----------------------------------


def _robot(x: float, y: float, heading: float) -> dict[str, Any]:
    return {
        "type": "circle", "id": "robot", "x": x, "y": y, "r": RADIUS, "color": BLUE,
        "heading": round(math.degrees(heading), 1),
    }


def _target(kind: str, point: list[float], color: str) -> dict[str, Any]:
    return {"type": "circle", "id": f"{kind}{point}", "x": point[0], "y": point[1], "r": 0.13, "color": color}


def _world_scene(state: dict, config: dict) -> dict[str, Any]:
    items: list[dict[str, Any]] = [
        {"type": "rect", "x": x, "y": y, "w": w, "h": h, "color": GRAY} for x, y, w, h in config["obstacles"]
    ]
    if len(state["trail"]) > 1:
        items.append({"type": "line", "points": state["trail"], "color": BLUE})
    items += [_target("target", t, RED) for t in state["targets"]]
    return {"size": config["size"], "items": [*items, _robot(*state["pose"])]}


def _perception_scene(reading: dict) -> dict[str, Any]:
    """Robot-centered, forward is up."""

    def at(bearing: float, distance: float) -> list[float]:
        return _round((VIEW + distance * math.sin(bearing), VIEW - distance * math.cos(bearing)))

    items: list[dict[str, Any]] = [
        {"type": "line", "points": [[VIEW, VIEW], at(a, r)], "color": GRAY if r >= VIEW else GREEN}
        for a, r in zip(RAYS, reading["ranges"])
    ]
    for i, blob in enumerate(reading["blobs"]):
        x, y = at(*blob)
        items.append({"type": "circle", "id": f"blob{i}", "x": x, "y": y, "r": 0.13, "color": RED})
    return {"size": [2 * VIEW, VIEW + 0.4], "items": [*items, _robot(VIEW, VIEW, -math.pi / 2)]}


def _think_scene(state: dict, config: dict) -> dict[str, Any]:
    """What Think believes: it has never been told about the obstacles."""
    items = [_target("place", p, GRAY) for p in state["to_visit"]]
    items += [_target("known", k, RED) for k in state["known"]]
    if state["goal"]:
        items.insert(0, {"type": "line", "points": [state["pose"][:2], state["goal"]], "color": GREEN})
    return {"size": config["size"], "items": [*items, _robot(*state["pose"])]}


RULES = {
    "robot_world": robot_world,
    "robot_perception": robot_perception,
    "robot_think": robot_think,
    "robot_action": robot_action,
}
