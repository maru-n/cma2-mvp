"""The asyncio scheduler: many Modules at once, one Turn at a time per Module."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .errors import CMAError
from .kernel import Activation, Kernel
from .llm import LLMProvider, run_llm

log = logging.getLogger(__name__)


class Runtime:
    def __init__(
        self,
        kernel: Kernel,
        provider: LLMProvider | None = None,
        record_llm_raw: bool = False,
    ):
        self.kernel = kernel
        self.provider = provider
        self.record_llm_raw = record_llm_raw
        self._tasks: set[asyncio.Task] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._cursor: str | None = None

    @property
    def status(self) -> str:
        return self.kernel.system.status

    def resume(self) -> None:
        if self.status != "paused":
            raise CMAError(f"the System is {self.status}")
        self.kernel.set_status("running")
        self._dispatch()

    async def pause(self) -> None:
        """Stop dispatching and wait for running Turns. Waiting Events stay queued."""
        if self.status == "running":
            self.kernel.set_status("pausing")
        await self._idle.wait()
        if self.status == "pausing":
            self.kernel.set_status("paused")

    def send(self, target: str, data: Any) -> str:
        event_id = self.kernel.send(target, data)
        self._dispatch()
        return event_id

    async def wait_idle(self) -> None:
        """Wait until no Turn is running and none can start."""
        await self._idle.wait()

    def _dispatch(self) -> None:
        while (
            self.status == "running"
            and len(self._tasks) < self.kernel.system.policy["max_active"]
            and (module_id := self.kernel.next_ready(self._cursor))
        ):
            self._cursor = module_id
            is_llm = self.kernel.system.modules[module_id].behavior["type"] == "llm"
            activation = self.kernel.begin_turn(
                module_id, charge_llm=is_llm and self.provider is not None
            )
            self._tasks.add(asyncio.create_task(self._turn(activation)))
        if self._tasks:
            self._idle.clear()
        else:
            self._idle.set()

    async def _turn(self, activation: Activation) -> None:
        try:
            result = await self._compute(activation)
            self.kernel.commit_turn(activation, result)
        except CMAError as error:
            self.kernel.fail_turn(activation, str(error))
        except Exception as error:
            # The text of a foreign exception may hold private data: history gets its type only.
            log.debug("turn of %s failed", activation.module_id, exc_info=True)
            self.kernel.fail_turn(activation, f"handler raised {type(error).__name__}")
        finally:
            self._tasks.discard(asyncio.current_task())
            self._dispatch()

    async def _compute(self, activation: Activation) -> Any:
        behavior = activation.behavior
        if behavior["type"] == "llm":
            if self.provider is None:
                raise CMAError("no LLM provider is enabled")
            keep_raw = None
            if self.record_llm_raw:
                keep_raw = lambda text: setattr(activation, "raw_response", text)
            work = run_llm(
                self.provider, activation.view, activation.event, activation.context, keep_raw
            )
        else:
            handler = self.kernel.handlers[behavior["handler"]]
            work = handler(activation.view, activation.event, activation.context)

        # asyncio.wait rather than wait_for: a handler that ignores cancellation must not
        # keep the System from pausing. Whatever it returns later is discarded.
        timeout = self.kernel.system.policy["turn_timeout_s"]
        task = asyncio.ensure_future(work)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            raise CMAError(f"timeout after {timeout} s")
        if task.cancelled():
            raise CMAError("handler was cancelled")
        return task.result()
