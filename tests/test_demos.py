import asyncio
import json
import math
import random

import pytest
from helpers import failures, run
from test_image import EXAMPLES

from cma2 import CMAError, Runtime, load_seed, restore, snapshot
from cma2 import llm, rules_evolution, rules_robot
from cma2.behavior import human
from cma2.llm import ScriptedProvider
from cma2.model import check_state


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """The demos pace themselves for a human; here they run many times faster."""

    class Fast:
        @staticmethod
        async def sleep(seconds):
            await asyncio.sleep(seconds / 100)

    for module in (llm, rules_evolution, rules_robot):
        monkeypatch.setattr(module, "asyncio", Fast)


def named(kernel, name):
    return next(m for m in kernel.system.modules.values() if m.name == name)


async def until(condition, seconds=20):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


def script():
    return json.loads((EXAMPLES / "agent_script.json").read_text())


# --- evolution -----------------------------------------------------------------------


def test_organisms_inherit_a_varied_color_and_the_population_is_limited():
    random.seed(1)
    kernel = load_seed(EXAMPLES / "evolution_seed.json")
    kernel.set_policy("max_events", 600)

    async def play():
        runtime = Runtime(kernel)
        runtime.resume()
        await runtime.wait_idle()
        await runtime.pause()

    run(play())
    organisms = [m for m in kernel.system.modules.values() if m.behavior["handler"] == "organism"]
    children = [m for m in organisms if m.lineage["parent_id"]]
    assert max(m.lineage["generation"] for m in children) >= 3
    for child in children:
        parent = kernel.system.modules[child.lineage["parent_id"]]
        a, b = (m.behavior["config"] for m in (parent, child))
        assert {**a, "color": 0} == {**b, "color": 0}  # only the color varies
    assert len({m.name for m in children}) > len(children) / 2
    assert any(m.lifecycle == "terminated" for m in organisms)
    assert failures(kernel) == []
    assert named(kernel, "Census").state["scene"]["items"]


def test_likeness_to_the_climate_decides_who_gathers_energy_faster():
    def energy(color):
        organism = {"id": "m-1", "behavior": {"config": {"color": color}}, "state": {"age": 0, "energy": 0.0}}
        event = {"type": "message", "source": "m-1", "payload": {}}
        context = {"modules": [], "blackboards": {"climate": [{"data": {"color": "#3a7bd5"}}]}}
        return run(rules_evolution.organism(organism, event, context))["state"]["energy"]

    assert energy("#3a7bd5") > energy("#3ad5a0") > energy("#d5943a") > 0


def test_a_bad_color_does_not_change_the_climate():
    kernel = load_seed(EXAMPLES / "evolution_seed.json")
    for m in ("m-002", "m-003"):
        kernel.terminate(m)
    kernel.send("m-001", {"color": "blue"})

    async def play():
        runtime = Runtime(kernel)
        runtime.resume()
        await runtime.wait_idle()
        await runtime.pause()

    run(play())
    assert len(failures(kernel)) == 1 and len(kernel.board("climate")) == 1


# --- robot -------------------------------------------------------------------------------


def test_the_robot_collects_every_target_and_notices_a_new_one(tmp_path):
    kernel = load_seed(EXAMPLES / "robot_seed.json")
    path = tmp_path / "robot.cmaimage.json"

    async def first_half():
        runtime = Runtime(kernel)
        runtime.resume()
        await until(lambda: len(named(kernel, "World").state.get("collected", [])) >= 2)
        await runtime.pause()
        snapshot(kernel, path)

    run(first_half())
    again = restore(path)  # the mission goes on in another System

    async def second_half():
        runtime = Runtime(again)
        runtime.resume()
        async with asyncio.timeout(30):
            await runtime.wait_idle()
            state = named(again, "World").state
            assert state["targets"] == [] and len(state["collected"]) == 5
            assert math.dist(state["pose"][:2], (1, 1)) < 0.5  # back home, and parked
            runtime.send(named(again, "World").id, {"target": [8.5, 7]})
            await runtime.wait_idle()
            await runtime.pause()

    run(second_half())
    assert len(named(again, "World").state["collected"]) == 6
    assert failures(kernel) == failures(again) == []


def test_without_think_the_robot_only_finishes_its_last_goal():
    kernel = load_seed(EXAMPLES / "robot_seed.json")

    async def play():
        runtime = Runtime(kernel)
        runtime.resume()
        await until(lambda: named(kernel, "Action").state.get("goal"))
        await runtime.pause()
        kernel.sleep(named(kernel, "Think").id)
        goal = named(kernel, "Action").state["goal"]
        runtime.resume()
        await until(lambda: named(kernel, "Action").state["goal"] is None)
        await runtime.pause()
        there = named(kernel, "World").state["pose"]
        assert math.dist(there[:2], goal) < 0.5
        kernel.wake(named(kernel, "Think").id)
        runtime.resume()
        await until(lambda: named(kernel, "World").state["collected"])
        await runtime.pause()

    run(play())
    assert failures(kernel) == []


def test_the_robot_never_enters_an_obstacle():
    config = json.loads((EXAMPLES / "robot_seed.json").read_text())["modules"][0]["behavior"]["config"]
    state = {"pose": [2.6, 1.0, 0.0], "motor": [9.0, 0.0], "motor_age": 0, "targets": [], "collected": [], "trail": []}
    for _ in range(4):
        rules_robot._move(state, config)
    assert state["pose"][0] <= 3 - rules_robot.RADIUS
    rules_robot._move(state, config)
    assert state["motor"] == [0.0, 0.0]  # no command for too long


# --- agent ---------------------------------------------------------------------------------


def test_the_scripted_agent_builds_a_team_and_answers():
    kernel = load_seed(EXAMPLES / "agent_seed.json")

    async def play():
        runtime = Runtime(kernel, ScriptedProvider(script()))
        runtime.resume()
        await runtime.wait_idle()
        assert len(kernel.system.modules) == 2  # nothing happens before a human gives a task
        runtime.send("m-001", {"text": "a task"})
        await until(lambda: len(kernel.system.modules) == 5)
        runtime.send("m-001", {"text": "one more thing"})
        await runtime.wait_idle()
        await runtime.pause()

    run(play())
    assert failures(kernel) == []
    assert [m["lifecycle"] for m in kernel.modules()] == ["alive"] * 5 + ["terminated"]
    talk = named(kernel, "Human").state["talk"]
    assert [t["text"] for t in talk if t["from"] == "human"] == ["a task", "one more thing"]
    assert talk[-1] == {"from": "Agent", "text": kernel.board("answer")[0]["data"]["text"]}
    assert len(kernel.board("work")) == 5 and len(kernel.board("answer")) == 1


def test_the_human_module_keeps_the_conversation_within_the_state_limit():
    module = {"name": "Human", "behavior": {"config": {"to": "Nobody"}}, "state": {"talk": []}}
    context = {"modules": [{"id": "m-002", "name": "Agent", "lifecycle": "alive"}]}

    def say(source, payload):
        event = {"type": "message", "source": source, "payload": payload}
        result = run(human(module, event, context))
        module["state"] = result["state"]
        return result["actions"]

    assert say("human", {"text": "hello"}) == []
    assert "Nobody" in module["state"]["talk"][-1]["text"]
    module["behavior"]["config"]["to"] = "Agent"
    assert say("human", {"text": "hello"})[0]["data"] == {"from_human": "hello"}
    assert say("m-002", {"finding": 1}) == [] and module["state"]["talk"][-1]["text"] == '{"finding": 1}'
    for i in range(20):
        say("m-002", {"text": f"{i}" + "あ" * 9000})
    check_state(module["state"])
    assert module["state"]["talk"][-1]["text"].startswith("19")


def test_a_script_is_checked_and_reports_what_it_does_not_cover():
    for bad in ({}, {"replies": 1}, {"replies": [{"when": {"name": "A"}, "reply": {}}]},
                {"replies": [{"when": {"name": "A", "event": "birth"}, "reply": {}, "delay_s": -1}]}):
        with pytest.raises(CMAError):
            ScriptedProvider(bad)
    kernel = load_seed(EXAMPLES / "agent_seed.json")

    async def play():
        runtime = Runtime(kernel, ScriptedProvider({"replies": []}))
        runtime.resume()
        await runtime.wait_idle()
        await runtime.pause()

    run(play())
    assert "no reply" in failures(kernel)[0]
