import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import COUNTER, kernel_with, kinds, run, settle, spec

from cma2 import CMAError, fork, load_seed, restore, snapshot

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.fixture
def evolved(tmp_path):
    """The demo System after it has changed itself, with one Message still waiting."""
    kernel = load_seed(EXAMPLES / "seed.json")
    run(settle(kernel))
    kernel.send("m-001", {"text": "later"})
    path = tmp_path / "evolved.cmaimage.json"
    snapshot(kernel, path)
    return kernel, path


def test_demo_system_differs_from_its_seed(evolved):
    kernel, _ = evolved
    assert [(m["name"], m["lifecycle"]) for m in kernel.modules()] == [
        ("General", "alive"), ("Counter", "alive"), ("Worker", "alive"), ("Temporary", "terminated"),
    ]
    assert kernel.inspect("m-001")["behavior"] == COUNTER
    assert [e["author"] for e in kernel.board("public")] == ["m-003", "m-004"]


def test_restore_in_another_process(evolved, tmp_path):
    kernel, path = evolved
    script = tmp_path / "other" / "restore.py"
    script.parent.mkdir()
    script.write_text(
        "import asyncio, json, sys\n"
        "from cma2 import Runtime, restore\n"
        "async def main():\n"
        "    kernel = restore(sys.argv[1])\n"
        "    before = kernel.system.to_dict()\n"
        "    runtime = Runtime(kernel)\n"
        "    runtime.resume()\n"
        "    await runtime.wait_idle()\n"
        "    await runtime.pause()\n"
        "    print(json.dumps([before, kernel.system.to_dict()]))\n"
        "asyncio.run(main())\n"
    )
    done = subprocess.run(
        [sys.executable, str(script), str(path)], capture_output=True, text=True, check=True
    )
    before, after = json.loads(done.stdout)
    assert before == kernel.system.to_dict()  # IDs, State, Mailbox, lineage, usage, history...
    new = after["history"][len(before["history"]) :]
    assert [h["kind"] for h in new] == ["system.resumed", "turn.committed", "system.paused"]
    assert after["modules"]["m-001"]["state"]["count"] == 1
    assert after["usage"]["events_started"] == before["usage"]["events_started"] + 1


def test_fork_is_a_separate_system(evolved):
    kernel, path = evolved
    data = path.read_bytes()
    branch, twin = fork(path), fork(path)
    ids = {kernel.system.system_id, branch.system.system_id, twin.system.system_id}
    assert len(ids) == 3
    assert branch.system.origin["system_id"] == kernel.system.system_id
    assert branch.system.usage == kernel.system.usage
    assert branch.inspect("m-001") == kernel.inspect("m-001")

    branch.terminate("m-002")
    branch.append("public", "branch only")
    run(settle(branch))
    assert twin.inspect("m-002")["lifecycle"] == kernel.inspect("m-002")["lifecycle"] == "alive"
    assert len(twin.board("public")) == len(kernel.board("public")) == 2
    assert path.read_bytes() == data
    assert "system.forked" in kinds(branch) and "system.forked" not in kinds(kernel)


def test_unhandled_birth_is_kept_once(tmp_path):
    kernel, (m,) = kernel_with(None, spec())
    snapshot(kernel, tmp_path / "i.json")
    again = restore(tmp_path / "i.json")
    assert [e["type"] for e in again.inspect(m)["mailbox"]] == ["birth"]


def test_snapshot_never_overwrites_silently_or_leaves_debris(evolved, tmp_path):
    kernel, path = evolved
    data = path.read_bytes()
    kernel.append("public", 1)
    with pytest.raises(CMAError, match="already exists"):
        snapshot(kernel, path)
    assert path.read_bytes() == data
    kernel.system.name = "\n"  # an invalid System is never published
    with pytest.raises(CMAError):
        snapshot(kernel, path, overwrite=True)
    assert path.read_bytes() == data
    kernel.system.name = "ok"
    snapshot(kernel, path, overwrite=True)
    assert restore(path).system.to_dict() == kernel.system.to_dict()
    with pytest.raises(CMAError, match="cannot write"):
        snapshot(kernel, tmp_path / "missing" / "i.json")
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def _set(*keys, value):
    def change(image):
        for key in keys[:-1]:
            image = image[key]
        image[keys[-1]] = value

    return change


def _delete(key):
    return lambda image: image.pop(key)


def _duplicate_event(image):
    mailbox = image["modules"]["m-001"]["mailbox"]
    mailbox.append(copy.deepcopy(mailbox[0]))


@pytest.mark.parametrize(
    "change",
    [
        _set("schema_version", value=2),
        _set("runtime_version", value="9"),
        _set("status", value="running"),
        _set("extra", value=1),
        _delete("policy"),
        _delete("counters"),
        _set("policy", "max_modules", value=2),
        _set("policy", "max_events", value="many"),
        _set("usage", "events_started", value=-1),
        _set("counters", "module", value=1),
        _set("modules", value=[]),
        _set("modules", "m-001", value=None),
        _set("modules", "m-001", "id", value="m-002"),
        _set("modules", "m-001", "behavior", value={"type": "rule", "handler": "unknown"}),
        _set("modules", "m-001", "capabilities", value=["root"]),
        _set("modules", "m-003", "capabilities", value=["module.create"]),
        _set("modules", "m-003", "lineage", value={"parent_id": "m-009", "generation": 1}),
        _set("modules", "m-003", "lineage", value={"parent_id": "m-001", "generation": 5}),
        _set("modules", "m-001", "lineage", value={"parent_id": "m-003", "generation": 2}),
        _set("modules", "m-001", "lineage", value=[]),
        _set("modules", "m-001", "lifecycle", value="terminated"),
        _set("modules", "m-001", "mailbox", 0, "target", value="m-002"),
        _set("modules", "m-001", "mailbox", 0, "source", value="m-099"),
        _set("modules", "m-001", "mailbox", 0, "type", value="timer"),
        _duplicate_event,
        _set("blackboards", "public", 0, "author", value="m-099"),
        _set("blackboards", "public", 1, "id", value="bentry-001"),
        _set("blackboards", "public", 0, "data", value="x" * 70_000),
        _set("history", 0, "seq", value=9),
        _set("origin", value="somewhere"),
    ],
)
def test_broken_images_are_refused(evolved, change):
    _, path = evolved
    image = json.loads(path.read_text())
    change(image)
    path.write_text(json.dumps(image))
    with pytest.raises(CMAError):
        restore(path)


@pytest.mark.parametrize("text", ["", "[]", "null", "{", "\xff", '{"modules": {"a": 1, "a": 2}}', "[" * 100_000])
def test_garbage_is_refused(tmp_path, text):
    path = tmp_path / "x.json"
    path.write_bytes(text.encode("latin-1"))
    for load in (restore, fork, load_seed):
        with pytest.raises(CMAError):
            load(path)


@pytest.mark.parametrize(
    "seed",
    [
        {"name": "x", "modules": [{"name": "a", "behavior": COUNTER, "id": "m-001"}]},
        {"name": "x", "modules": {}},
        {"name": "x", "blackboards": ["a", "a"]},
        {"name": "x", "blackboards": [["a"]]},
        {"name": "x", "policy": {"max_everything": 1}},
        {"modules": []},
    ],
)
def test_bad_seeds_are_refused(tmp_path, seed):
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(seed))
    with pytest.raises(CMAError):
        load_seed(path)
