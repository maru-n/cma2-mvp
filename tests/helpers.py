import asyncio

from cma2 import Runtime, new_system
from cma2.behavior import RULES
from cma2.model import CAPABILITIES

COUNTER = {"type": "rule", "handler": "counter", "config": {}}
LLM = {"type": "llm", "prompt": "Do something.", "model": "default"}


def rule(handler, **config):
    return {"type": "rule", "handler": handler, "config": config}


def spec(name="M", behavior=COUNTER, state=None, capabilities=CAPABILITIES):
    return {
        "name": name,
        "behavior": behavior,
        "state": state or {},
        "capabilities": list(capabilities),
    }


def proposing(*actions, state=None, on="message"):
    """A handler that returns fixed actions for one Event type and nothing otherwise."""

    async def handler(module, event, context):
        if event["type"] != on:
            return {"state": module["state"], "actions": []}
        return {"state": module["state"] if state is None else state, "actions": list(actions)}

    return handler


def kernel_with(handlers=None, *specs, policy=None, boards=("public",)):
    kernel = new_system("test", boards, policy, {**RULES, **(handlers or {})})
    ids = [kernel.create(s) for s in specs]
    return kernel, ids


async def settle(kernel, provider=None, **options):
    """Resume, run until idle, pause."""
    runtime = Runtime(kernel, provider, **options)
    runtime.resume()
    async with asyncio.timeout(5):
        await runtime.wait_idle()
        await runtime.pause()
    return runtime


def run(coroutine):
    return asyncio.run(coroutine)


def kinds(kernel):
    return [h["kind"] for h in kernel.history()]


def failures(kernel):
    return [h["error"] for h in kernel.history() if h["kind"] == "turn.failed"]
