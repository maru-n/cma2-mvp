"""The browser GUI: another view of the same Kernel. Like the Shell, it holds no state of its own.

HTTP is served from threads, but every request is handed to the asyncio loop, because the
Kernel may only be called there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socketserver
import threading
import uuid
import webbrowser
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import image, model
from .errors import CMAError
from .kernel import Kernel
from .llm import ScriptedProvider
from .runtime import Runtime

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
MAX_BODY_BYTES = 1024 * 1024
CSP = "default-src 'self'; img-src data:; frame-ancestors 'none'"
SHOWN_HISTORY = 200
SHOWN_ENTRIES = 100
FILES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}


class Gui:
    """What the page can see and do. Call it on the loop only."""

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.kernel: Kernel = runtime.kernel
        self.saved_at = self.kernel.changes
        self.run_id = uuid.uuid4().hex  # a page left open notices that the process was restarted
        # name -> (function, argument names)
        self.commands = {
            "resume": (self.runtime.resume, ()),
            "pause": (self.runtime.pause, ()),
            "send": (lambda target, data: self.runtime.send(target, _json(data)), ("target", "data")),
            "append": (lambda board, data: self.kernel.append(board, _json(data)), ("board", "data")),
            "create": (lambda spec: self.kernel.create(_json(spec)), ("spec",)),
            "clone": (self.kernel.clone, ("source", "inherit_state")),
            "modify": (lambda id, behavior: self.kernel.modify(id, _json(behavior)), ("id", "behavior")),
            "sleep": (self.kernel.sleep, ("module_id",)),
            "wake": (self.kernel.wake, ("module_id",)),
            "terminate": (self.kernel.terminate, ("module_id",)),
            "policy": (lambda key, value: self.kernel.set_policy(key, _json(value)), ("key", "value")),
            "snapshot": (self.snapshot, ("path", "overwrite")),
        }

    @property
    def dirty(self) -> bool:
        return self.kernel.changes != self.saved_at

    async def run(self, name: str, arguments: Any) -> Any:
        if name not in self.commands:
            raise CMAError(f"unknown command {name[:80]!r}")
        function, names = self.commands[name]
        model.check_object(arguments, name, names)
        result = function(**arguments)
        return await result if asyncio.iscoroutine(result) else result

    def snapshot(self, path: Any, overwrite: Any) -> str:
        if not isinstance(path, str) or not path.strip():
            raise CMAError("snapshot: a path is needed")
        target = Path(path.strip()).expanduser().absolute()
        image.snapshot(self.kernel, target, overwrite=overwrite is True)
        self.saved_at = self.kernel.changes
        return str(target)

    async def state(self, version: str, module: str | None, board: str | None) -> dict[str, Any]:
        """Everything the page draws, or only the version if nothing has changed."""
        kernel, system = self.kernel, self.kernel.system
        current = json.dumps(
            [self.run_id, kernel.changes, self.saved_at, system.status, module, board]
        )
        if version == current:
            return {"version": current, "unchanged": True}
        living = [m for m in system.modules.values() if m.lifecycle != "terminated"]
        return {
            "version": current,
            "run": self.run_id,
            "system_id": system.system_id,
            "name": system.name,
            "origin": system.origin,
            "status": system.status,
            "usage": system.usage,
            "policy": system.policy,
            "exhausted": kernel.exhausted(),
            "dirty": self.dirty,
            "llm": self.runtime.provider is not None,
            "llm_scripted": isinstance(self.runtime.provider, ScriptedProvider),
            "llm_missing": self.runtime.provider is None
            and any(m.behavior["type"] == "llm" for m in living),
            "handlers": sorted(kernel.handlers),
            "capabilities": model.CAPABILITIES,
            "modules": [
                {
                    **row,
                    "behavior": m.behavior.get("handler", "llm"),
                    "revision": m.revision,
                    "parent": m.lineage["parent_id"],
                    # Conventions a State may use to be drawn: a color, a scene, a conversation.
                    "color": m.state.get("color"),
                    "scene": "scene" in m.state,
                    "talk": "talk" in m.state,
                }
                for row in kernel.modules()
                for m in (system.modules[row["id"]],)
            ],
            "boards": kernel.boards(),
            "edges": self._edges(),
            "history": kernel.history(SHOWN_HISTORY),
            "module": kernel.inspect(module) if module in system.modules else None,
            "board": kernel.board(board)[-SHOWN_ENTRIES:] if board in system.blackboards else None,
        }

    def _edges(self) -> list[dict[str, Any]]:
        """Observed communication, not fixed wiring: who has sent to whom, and written where.

        Messages come from the Events in history and in the Mailboxes, so those whose
        history has been trimmed are no longer counted.
        """
        system = self.kernel.system
        count: Counter[tuple[str, str, str]] = Counter()
        for entry in system.history:
            if entry["kind"] in ("turn.committed", "turn.failed"):
                event = entry["event"]
                if event["type"] == "message":
                    count["message", event["source"], entry["module"]] += 1
        for m in system.modules.values():
            for event in m.mailbox:
                if event.type == "message":
                    count["message", event.source, m.id] += 1
        for name, entries in system.blackboards.items():
            for entry in entries:
                count["append", entry["author"], name] += 1
        return [
            {"kind": kind, "from": source, "to": target, "count": n}
            for (kind, source, target), n in count.items()
            if source in system.modules  # a human is not drawn
        ]


def _json(text: Any) -> Any:
    if not isinstance(text, str):
        raise CMAError("the JSON must be given as text")
    return model.parse_json(text, "input")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, gui: Gui, loop: asyncio.AbstractEventLoop):
        self.gui, self.loop = gui, loop
        super().__init__((HOST, port), _Handler)
        self.hosts = {f"{name}:{self.server_port}" for name in (HOST, "localhost")}

    def server_bind(self) -> None:
        # HTTPServer would look up the host name here, which can take seconds on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 30

    def do_GET(self) -> None:
        if not self._trusted():
            return
        url = urlsplit(self.path)
        if url.path == "/api/state":
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            self._answer(
                self.server.gui.state(query.get("v", ""), query.get("module"), query.get("board"))
            )
        elif url.path in FILES:
            name, kind = FILES[url.path]
            data = resources.files("cma2").joinpath("web", name).read_bytes()
            self._send(200, data, f"{kind}; charset=utf-8")
        else:
            self._error(404, "not found")

    def do_POST(self) -> None:
        if not self._trusted():
            return
        # A foreign page cannot send this type without a CORS preflight, which is never granted.
        if self.headers.get_content_type() != "application/json":
            return self._error(415, "the body must be application/json")
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or int(length) > MAX_BODY_BYTES:
            return self._error(413, f"the body must be at most {MAX_BODY_BYTES} bytes")
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            return self._error(404, "not found")
        try:
            arguments = model.parse_json(self.rfile.read(int(length)), "request")
        except CMAError as error:
            return self._error(400, str(error))
        self._answer(self.server.gui.run(path.removeprefix("/api/"), arguments))

    def _trusted(self) -> bool:
        """Other web sites must not drive the System: check Host (DNS rebinding) and Origin."""
        host, origin = self.headers.get("Host"), self.headers.get("Origin")
        if host in self.server.hosts and origin in (None, f"http://{host}"):
            return True
        self._error(403, "forbidden")
        return False

    def _answer(self, work: Any) -> None:
        async def encoded() -> bytes:
            # Encoded on the loop, so that no Turn can change the System halfway.
            return json.dumps({"result": await work}).encode()

        try:
            data = asyncio.run_coroutine_threadsafe(encoded(), self.server.loop).result()
        except CMAError as error:
            self._error(400, str(error))
        except Exception as error:
            log.debug("request failed", exc_info=True)
            self._error(500, f"internal error: {type(error).__name__}")
        else:
            self._send(200, data, "application/json")

    def _error(self, status: int, message: str) -> None:
        self._send(status, json.dumps({"error": message}).encode(), "application/json")

    def _send(self, status: int, data: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        log.debug(format, *args)


async def serve(runtime: Runtime, port: int, open_browser: bool) -> None:
    """Serve until Ctrl-C. Unsaved changes ask for a second one."""
    gui = Gui(runtime)
    try:
        server = _Server(port, gui, asyncio.get_running_loop())
    except (OSError, OverflowError) as error:
        reason = getattr(error, "strerror", None) or error
        raise CMAError(f"cannot listen on port {port}: {reason}; try --port") from None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{HOST}:{server.server_port}/"
    system = runtime.kernel.system
    print(f"CMA 2.0 GUI: {system.name} ({system.system_id}), paused.")
    print(f"{url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:  # Ctrl-C
            asyncio.current_task().uncancel()
        print("\ninterrupted; waiting for running Turns", flush=True)
        await runtime.pause()
        if gui.dirty:
            print("paused; there are unsaved changes. Save them in the browser,")
            print("or press Ctrl-C again to discard them.", flush=True)
            await asyncio.Event().wait()  # the second Ctrl-C ends asyncio.run
    finally:
        server.shutdown()
        server.server_close()
