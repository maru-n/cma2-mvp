"""The command line and the interactive Shell.

The Shell holds no state of its own: every command goes to the Kernel.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from . import gui, image, model
from .errors import CMAError
from .kernel import Kernel
from .llm import LLMProvider, OpenAIProvider, ScriptedProvider
from .runtime import Runtime

HELP = """\
observe (any time)
  status                     System ID, status, usage and budgets
  modules                    list Modules
  inspect <id>               one Module: Behavior, State, capabilities, lineage, Mailbox
  boards | board <name>      list Blackboards | show one
  history [n]                last n entries (default 30, 0 = all)
run
  resume | pause             start | stop cooperatively
  wait [seconds]             wait until nothing is left to run (default 60)
  send <id> <json>           send a Message (any time)
change (while paused)
  append <board> <json>      add a Blackboard entry
  create <file.json>         create a Module from a spec
  clone <id>                 copy the Behavior into a new Module with empty State
  modify <id> <file.json>    replace the Behavior
  sleep | wake | terminate <id>
  policy <key> <value>       change a limit, for example: policy max_events 500
save and leave
  snapshot <path> [--overwrite]
  quit                       asks again if there are unsaved changes
"""


class Shell:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.kernel: Kernel = runtime.kernel
        self.saved_at = self.kernel.changes
        self.quit_requested = False
        self.done = False
        # name -> (function, minimum words, maximum words, last word is raw JSON)
        self.commands: dict[str, tuple[Callable[..., Awaitable[None] | None], int, int, bool]] = {
            "help": (lambda: print(HELP, end=""), 0, 0, False),
            "status": (self.status, 0, 0, False),
            "modules": (self.modules, 0, 0, False),
            "inspect": (lambda i: _show(self.kernel.inspect(i)), 1, 1, False),
            "boards": (self.boards, 0, 0, False),
            "board": (lambda name: _show(self.kernel.board(name)), 1, 1, False),
            "history": (self.history, 0, 1, False),
            "resume": (self.resume, 0, 0, False),
            "pause": (self.pause, 0, 0, False),
            "wait": (self.wait, 0, 1, False),
            "send": (self.send, 2, 2, True),
            "append": (self.append, 2, 2, True),
            "create": (self.create, 1, 1, False),
            "clone": (lambda i: print("created", self.kernel.clone(i)), 1, 1, False),
            "modify": (self.modify, 2, 2, False),
            "sleep": (lambda i: self.kernel.sleep(i), 1, 1, False),
            "wake": (lambda i: self.kernel.wake(i), 1, 1, False),
            "terminate": (lambda i: self.kernel.terminate(i), 1, 1, False),
            "policy": (self.policy, 2, 2, True),
            "snapshot": (self.snapshot, 1, 2, False),
            "quit": (self.quit, 0, 0, False),
        }

    @property
    def dirty(self) -> bool:
        return self.kernel.changes != self.saved_at

    async def run_line(self, line: str) -> None:
        """Run one command. A mistake prints an error and never stops the Runtime."""
        name, _, rest = line.strip().partition(" ")
        if not name:
            return
        if name != "quit":
            self.quit_requested = False
        try:
            if name not in self.commands:
                raise CMAError(f"unknown command {name!r}; try help")
            function, least, most, raw_json = self.commands[name]
            words = rest.split(maxsplit=most - 1) if raw_json else shlex.split(rest)
            if not least <= len(words) <= most:
                raise CMAError(f"wrong number of arguments for {name}; try help")
            result = function(*words)
            if result is not None:
                await result
        except CMAError as error:
            print(f"error: {error}")
        except ValueError as error:  # unbalanced quotes
            print(f"error: {error}")

    # --- commands ------------------------------------------------------------

    def status(self) -> None:
        system = self.kernel.system
        print(f"system   {system.system_id} ({system.name})")
        print(f"status   {system.status}")
        if system.origin:
            print(f"origin   {system.origin['system_id']} via {system.origin['image']}")
        for used, limit in (("events_started", "max_events"), ("llm_calls_started", "max_llm_calls")):
            mark = "  EXHAUSTED: dispatch stopped" if limit in self.kernel.exhausted() else ""
            print(f"{used:<18} {system.usage[used]} / {system.policy[limit]}{mark}")
        print("policy  ", _compact(system.policy))
        print("unsaved changes" if self.dirty else "no unsaved changes")

    def modules(self) -> None:
        row = "{:<8} {:<11} {:<7} {:>7}  {}"
        print(row.format("ID", "LIFECYCLE", "ACTIVE", "MAILBOX", "NAME"))
        for m in self.kernel.modules():
            active = "yes" if m["active"] else "-"
            print(row.format(m["id"], m["lifecycle"], active, m["mailbox"], m["name"]))

    def boards(self) -> None:
        for name, count in self.kernel.boards().items():
            print(f"{name}  ({count} entries)")

    def history(self, count: str = "30") -> None:
        if not count.isdecimal():
            raise CMAError("history: n must be a non-negative integer")
        for entry in self.kernel.history()[-int(count) :]:
            rest = {k: v for k, v in entry.items() if k not in ("seq", "time", "kind")}
            print(f"{entry['seq']:>5} {entry['time'][11:23]}Z {entry['kind']:<18} {_compact(rest)}")

    def resume(self) -> None:
        self.runtime.resume()
        print("running")

    async def pause(self) -> None:
        await self.runtime.pause()
        print("paused")

    async def wait(self, seconds: str = "60") -> None:
        try:
            timeout = float(seconds)
        except ValueError:
            raise CMAError("wait: seconds must be a number") from None
        try:
            await asyncio.wait_for(self.runtime.wait_idle(), timeout)
            print("idle")
        except TimeoutError:
            print("still active")

    def send(self, target: str, data: str) -> None:
        print("queued", self.runtime.send(target, model.parse_json(data, "argument")))

    def append(self, board: str, data: str) -> None:
        print("added", self.kernel.append(board, model.parse_json(data, "argument")))

    def create(self, path: str) -> None:
        print("created", self.kernel.create(model.parse_json(image.read_file(path), path)))

    def modify(self, module_id: str, path: str) -> None:
        self.kernel.modify(module_id, model.parse_json(image.read_file(path), path))

    def policy(self, key: str, value: str) -> None:
        self.kernel.set_policy(key, model.parse_json(value, "argument"))

    def snapshot(self, *words: str) -> None:
        paths = [w for w in words if w != "--overwrite"]
        if len(paths) != 1:
            raise CMAError("usage: snapshot <path> [--overwrite]")
        image.snapshot(self.kernel, paths[0], overwrite="--overwrite" in words)
        self.saved_at = self.kernel.changes
        print("saved", paths[0])

    async def quit(self) -> None:
        await self.runtime.pause()
        if self.dirty and not self.quit_requested:
            self.quit_requested = True
            print("paused; there are unsaved changes. snapshot <path> to keep them,")
            print("or quit again to discard them.")
            return
        self.done = True


def _compact(value: Any) -> str:
    # Escaped, so that Module output cannot send control sequences to the terminal.
    text = json.dumps(value, ensure_ascii=False)
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


def _show(value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    print("".join(c if c.isprintable() or c == "\n" else f"\\u{ord(c):04x}" for c in text))


def _prepare_terminal() -> Callable[[], None]:
    """Enable line editing.

    After Ctrl-C the reading thread is abandoned inside readline, so the
    terminal mode that readline changed has to be put back here.
    """
    if not sys.stdin.isatty():
        return lambda: None
    try:
        import readline  # noqa: F401
        import termios
    except ImportError:  # Windows
        return lambda: None
    fd = sys.stdin.fileno()
    mode = termios.tcgetattr(fd)
    return lambda: termios.tcsetattr(fd, termios.TCSADRAIN, mode)


async def _read_line(prompt: str) -> str | None:
    """input() in a daemon thread: the loop keeps running, and Ctrl-C need not wait for Enter."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str | None] = loop.create_future()

    def read() -> None:
        try:
            line = input(prompt)
        except (EOFError, KeyboardInterrupt):
            line = None
        except UnicodeDecodeError:
            line = ""
        try:
            loop.call_soon_threadsafe(lambda: future.done() or future.set_result(line))
        except RuntimeError:
            pass  # the loop is already closed

    threading.Thread(target=read, daemon=True).start()
    return await future


async def _shell(runtime: Runtime) -> None:
    shell = Shell(runtime)
    system = runtime.kernel.system
    print(f"CMA 2.0 Shell: {system.name} ({system.system_id}), paused. Type help or resume.")
    if runtime.provider is None and any(
        m.behavior["type"] == "llm" and m.lifecycle != "terminated"
        for m in system.modules.values()
    ):
        print("warning: this System has llm Modules, but no LLM is enabled. If you resume,")
        print("their Events are consumed as failures. Start with --live-llm to run them.")
    prompt = "cma2> " if sys.stdin.isatty() else ""
    try:
        while not shell.done:
            line = await _read_line(prompt)
            if line is None:
                break
            await shell.run_line(line)
    except asyncio.CancelledError:  # Ctrl-C
        asyncio.current_task().uncancel()
        print("\ninterrupted; waiting for running Turns")
    if not shell.done:
        await runtime.pause()
        if shell.dirty:
            print("warning: unsaved changes were discarded", file=sys.stderr)


def _open(args: argparse.Namespace) -> Kernel:
    if args.fork and not args.image:
        raise CMAError("--fork needs --image")
    if args.image:
        return image.fork(args.image) if args.fork else image.restore(args.image)
    if args.seed:
        return image.load_seed(args.seed)
    return image.new_system()


def _provider(args: argparse.Namespace) -> LLMProvider | None:
    if args.scripted_llm:
        script = image.read_file(args.scripted_llm)
        return ScriptedProvider(model.parse_json(script, "script"))
    return OpenAIProvider.from_env() if args.live_llm else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cma2", description="CMA 2.0 MVP")
    commands = parser.add_subparsers(dest="command", required=True)
    shell = commands.add_parser("shell", help="open one System, paused, in an interactive Shell")
    web = commands.add_parser("gui", help="open one System, paused, in a browser")
    for command in (shell, web):
        source = command.add_mutually_exclusive_group()
        source.add_argument("--seed", metavar="FILE", help="start a new System from a seed")
        source.add_argument("--image", metavar="FILE", help="restore a System from an Image")
        command.add_argument("--fork", action="store_true", help="open the Image as a new System")
        llm = command.add_mutually_exclusive_group()
        llm.add_argument(
            "--scripted-llm",
            metavar="FILE",
            help="answer llm Modules from a prepared script: no model, no network, no cost",
        )
        llm.add_argument(
            "--live-llm",
            action="store_true",
            help="call the OpenAI API (needs OPENAI_API_KEY and CMA2_MODEL; costs money)",
        )
        command.add_argument(
            "--record-llm-raw", action="store_true", help="keep raw model output in history"
        )
    web.add_argument("--port", type=int, default=8765, help="default 8765; 0 picks a free one")
    web.add_argument("--no-browser", action="store_true", help="only print the address")
    args = parser.parse_args(argv)
    try:
        runtime = Runtime(_open(args), _provider(args), args.record_llm_raw)
    except CMAError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.command == "gui":
        try:
            asyncio.run(gui.serve(runtime, args.port, not args.no_browser))
        except CMAError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:  # a second Ctrl-C
            print("warning: unsaved changes were discarded", file=sys.stderr)
            return 130
        return 0
    restore_terminal = _prepare_terminal()
    try:
        asyncio.run(_shell(runtime))
    except KeyboardInterrupt:  # a second Ctrl-C
        return 130
    finally:
        restore_terminal()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
