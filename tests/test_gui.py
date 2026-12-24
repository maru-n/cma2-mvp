import asyncio
import json
import os
import signal
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
from helpers import COUNTER, kernel_with, proposing, run, settle, spec
from test_image import EXAMPLES

from cma2 import CMAError, Runtime
from cma2.gui import Gui


class Page:
    """A running `cma2 gui`, driven over HTTP."""

    def __init__(self, cwd, *options):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "cma2.cli", "gui", "--no-browser", "--port", "0", *options],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.process.stdout.readline()
        self.url = self.process.stdout.readline().split()[0].rstrip("/")

    def request(self, path, body=None, **headers):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **headers}
        request = urllib.request.Request(self.url + path, data, headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def call(self, name, **arguments):
        status, body = self.request(f"/api/{name}", arguments)
        return json.loads(body)["result"] if status == 200 else (status, json.loads(body)["error"])

    def state(self, query=""):
        return json.loads(self.request(f"/api/state?{query}")[1])["result"]


@pytest.fixture
def page(tmp_path):
    page = Page(tmp_path, "--seed", str(EXAMPLES / "seed.json"))
    yield page
    page.process.kill()
    page.process.communicate()


def test_a_system_can_be_run_changed_and_saved(page, tmp_path):
    assert page.state()["status"] == "paused" and not page.state()["dirty"]
    page.call("resume")
    assert page.call("append", board="public", data="1")[0] == 400  # running
    page.call("pause")
    state = page.state("module=m-001&board=public")
    assert [m["name"] for m in state["modules"]] == ["General", "Counter", "Worker", "Temporary"]
    assert state["module"]["behavior"]["handler"] == "counter" and len(state["board"]) == 2

    made = page.call("create", spec=json.dumps(spec("New")))
    child = page.call("clone", source=made, inherit_state=True)
    assert page.call("modify", id=child, behavior='{"type": "rule", "handler": "worker"}') is None
    for name in ("sleep", "wake", "terminate"):
        assert page.call(name, module_id=child) is None
    page.call("send", target=made, data='{"text": "hi"}')
    page.call("append", board="notes", data='"note"')
    page.call("policy", key="max_events", value="9")
    assert page.state()["policy"]["max_events"] == 9 and page.state()["dirty"]

    saved = page.call("snapshot", path="x.cmaimage.json", overwrite=False)
    assert saved == str(tmp_path / "x.cmaimage.json") and not page.state()["dirty"]
    assert json.loads((tmp_path / "x.cmaimage.json").read_text())["modules"][child]["lifecycle"] == "terminated"
    assert "already exists" in page.call("snapshot", path="x.cmaimage.json", overwrite=False)[1]


def test_unchanged_state_is_not_sent_again(page):
    version = page.state()["version"]
    query = urllib.request.quote(version)
    assert page.state(f"v={query}") == {"version": version, "unchanged": True}
    assert "modules" in page.state(f"v={query}&module=m-001")
    page.call("send", target="m-001", data="1")
    assert "modules" in page.state(f"v={query}")


def test_mistakes_are_reported(page):
    for name, arguments in (
        ("nonsense", {}), ("pause", {"x": 1}), ("send", {"target": "m-9", "data": "1"}),
        ("send", {"target": "m-001", "data": "{bad"}), ("send", {"target": ["m-001"], "data": 1}),
        ("snapshot", {"path": "", "overwrite": False}), ("sleep", {"module_id": None}),
    ):
        assert page.call(name, **arguments)[0] == 400
    assert page.request("/api/send", [1])[0] == 400
    assert page.request("/../cli.py")[0] == 404
    assert page.state()["status"] == "paused"


def test_other_sites_cannot_drive_the_system(page):
    assert page.request("/api/resume", {}, Origin="http://evil.example")[0] == 403
    assert page.request("/api/state", Host="evil.example")[0] == 403
    assert page.request("/api/resume", {}, **{"Content-Type": "text/plain"})[0] == 415
    assert page.state()["status"] == "paused"
    assert page.request("/api/resume", {}, Origin=page.url)[0] == 200


def test_the_page_is_served(page):
    for path, text in (("/", b"app.js"), ("/app.js", b"/api/state"), ("/style.css", b".node")):
        status, body = page.request(path)
        assert status == 200 and text in body


@pytest.mark.skipif(os.name == "nt", reason="needs SIGINT")
def test_ctrl_c_asks_again_when_there_are_unsaved_changes(tmp_path):
    page = Page(tmp_path)
    page.process.send_signal(signal.SIGINT)
    out, _ = page.process.communicate(timeout=10)
    assert page.process.returncode == 0 and "unsaved" not in out

    page = Page(tmp_path)
    page.call("append", board="public", data="1")
    page.process.send_signal(signal.SIGINT)
    lines = [page.process.stdout.readline() for _ in range(4)]
    assert "unsaved changes" in lines[2]
    assert page.state()["boards"] == {"public": 1}  # still served, so it can be saved
    page.process.send_signal(signal.SIGINT)
    _, err = page.process.communicate(timeout=10)
    assert page.process.returncode == 130 and "discarded" in err


def test_a_busy_port_is_reported(page, tmp_path):
    port = page.url.rpartition(":")[2]
    done = subprocess.run(
        [sys.executable, "-m", "cma2.cli", "gui", "--no-browser", "--port", port],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 1 and "cannot listen" in done.stderr


def test_edges_show_observed_communication():
    handlers = {
        "talk": proposing(
            {"op": "message.send", "target": "m-002", "data": 1},
            {"op": "blackboard.append", "board": "public", "data": 1},
        )
    }
    talk = {"type": "rule", "handler": "talk", "config": {}}
    kernel, (a, b) = kernel_with(handlers, spec("A", talk), spec("B", COUNTER))
    kernel.send(a, 1)
    run(settle(kernel))
    kernel.sleep(b)
    kernel.send(a, 2)
    run(settle(kernel))  # the second Message waits in the Mailbox of B

    async def edges():
        return (await Gui(Runtime(kernel)).state("", None, None))["edges"]

    assert sorted(asyncio.run(edges()), key=lambda e: e["kind"]) == [
        {"kind": "append", "from": a, "to": "public", "count": 2},
        {"kind": "message", "from": a, "to": b, "count": 2},
    ]


def test_commands_take_exactly_their_arguments():
    kernel, _ = kernel_with()
    with pytest.raises(CMAError):
        asyncio.run(Gui(Runtime(kernel)).run("clone", {"source": "m-001"}))
