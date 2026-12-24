"""The MVP scenario, offline. Each stage is a separate ``cma2 shell`` process.

    python examples/demo.py [directory for the Images]
"""

import subprocess
import sys
import tempfile
from pathlib import Path

SEED = Path(__file__).with_name("seed.json")


def shell(title: str, options: list[str], commands: list[str], cwd: Path) -> None:
    print(f"\n=== {title}\n$ cma2 shell {' '.join(options)}", flush=True)
    for command in commands:
        print(f"  > {command}")
    done = subprocess.run(
        [sys.executable, "-m", "cma2.cli", "shell", *options],
        input="\n".join(commands) + "\n",
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=cwd,
    )
    print(done.stdout + done.stderr, flush=True)
    if done.returncode or "error:" in done.stdout:
        raise SystemExit(f"stage failed: {title}")


def main(directory: Path) -> None:
    shell(
        "1. evolve from the seed, queue a Message, save",
        ["--seed", str(SEED)],
        ["modules", "resume", "wait", "pause", "modules", "history", "board public",
         'send m-001 {"text": "for later"}', "snapshot evolved.cmaimage.json", "quit"],
        directory,
    )
    shell(
        "2. restore without the seed; the waiting Message is handled once",
        ["--image", "evolved.cmaimage.json"],
        ["status", "inspect m-001", "resume", "wait", "pause", "inspect m-001",
         "snapshot continued.cmaimage.json", "quit"],
        directory,
    )
    shell(
        "3. fork the same Image and take another path",
        ["--image", "evolved.cmaimage.json", "--fork"],
        ["status", 'send m-003 {"text": "only in the fork"}', "resume", "wait", "pause",
         "clone m-003", "modules", "board public", "snapshot branch.cmaimage.json", "quit"],
        directory,
    )


if __name__ == "__main__":
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
        target.mkdir(parents=True, exist_ok=True)
        main(target)
    else:
        with tempfile.TemporaryDirectory() as temporary:
            main(Path(temporary))
