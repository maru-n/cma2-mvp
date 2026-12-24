import json
import os
import subprocess
import sys

from test_image import EXAMPLES


def shell(cwd, options, *lines):
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CMA2_MODEL")}
    return subprocess.run(
        [sys.executable, "-m", "cma2.cli", "shell", *options],
        input="\n".join(lines) + "\n", cwd=cwd, env=env, capture_output=True, text=True, timeout=30,
    )


def test_scripted_demo_runs(tmp_path):
    done = subprocess.run(
        [sys.executable, str(EXAMPLES / "demo.py"), str(tmp_path)], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stdout + done.stderr
    first, second, branch = (
        json.loads((tmp_path / f"{n}.cmaimage.json").read_text())
        for n in ("evolved", "continued", "branch")
    )
    assert first["system_id"] == second["system_id"] != branch["system_id"]
    assert second["modules"]["m-001"]["state"]["count"] == 1
    assert len(second["blackboards"]["public"]) == 2 and len(branch["blackboards"]["public"]) == 3


def test_every_management_command(tmp_path):
    (tmp_path / "spec.json").write_text(
        json.dumps({"name": "New", "behavior": {"type": "rule", "handler": "counter"}})
    )
    (tmp_path / "behavior.json").write_text(json.dumps({"type": "rule", "handler": "worker"}))
    done = shell(
        tmp_path, [],
        "create spec.json", "clone m-001", "modify m-002 behavior.json", "sleep m-002", "wake m-002",
        "terminate m-002", 'append public {"a": "b c"}', 'send m-001 "two words"', "policy max_events 9",
        "status", "boards", "inspect m-002", "history 0", "snapshot 'my image.json'", "quit",
    )
    assert "error" not in done.stdout and done.stderr == "" and done.returncode == 0
    image = json.loads((tmp_path / "my image.json").read_text())
    assert image["modules"]["m-002"]["behavior"]["handler"] == "worker"
    assert image["modules"]["m-001"]["mailbox"][1]["payload"] == "two words"
    assert image["policy"]["max_events"] == 9


def test_mistakes_do_not_stop_the_shell(tmp_path):
    lines = [
        "nonsense", "inspect", "inspect m-9", "board x", "send m-001 {bad", "send m-001",
        "create missing.json", "modify m-001 missing.json", 'inspect "', "history x", "wait x",
        "policy max_events -1", "snapshot", "snapshot --overwrite", "snapshot a b",
    ]
    done = shell(tmp_path, ["--seed", str(EXAMPLES / "seed.json")], *lines, "resume", "resume", "append public 1", "wait", "modules")
    assert done.stdout.count("error:") == len(lines) + 2
    assert "Temporary" in done.stdout and done.returncode == 0
    assert "discarded" in done.stderr  # end of input with unsaved changes


def test_quit_asks_again_when_there_are_unsaved_changes(tmp_path):
    done = shell(tmp_path, [], "append public 1", "quit", "boards", "quit", "quit", "boards")
    assert done.stdout.count("unsaved changes") == 2 and done.stdout.count("(1 entries)") == 1
    assert shell(tmp_path, [], "quit", "boards").stdout.count("entries") == 0


def test_startup_errors(tmp_path):
    for options, message in (
        (["--image", "none.json"], "cannot read"),
        (["--fork"], "--fork needs --image"),
        (["--live-llm"], "set OPENAI_API_KEY and CMA2_MODEL"),
    ):
        done = shell(tmp_path, options)
        assert done.returncode == 1 and message in done.stderr
    assert "no LLM is enabled" in shell(tmp_path, ["--seed", str(EXAMPLES / "llm_seed.json")]).stdout
