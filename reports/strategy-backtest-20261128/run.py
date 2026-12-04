"""Re-run the frozen EdgePulse strategy study locally, using only historical files."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = ROOT / "data/backtest-cache"
GROUPS = {
    "main": ["ledger/main_replay.py"],
    "kelly": ["btc/kelly.py", "btc/kelly_extended.py"],
    "direction": ["btc/direction.py", "btc/direction_delayed.py"],
    "events": ["events/events_replay.py"],
    "tail": ["events/tail_replay.py", "events/tail_tape.py"],
    "copy": ["copy/copy_replay.py"],
    "split": [],
}


def execute(script, *args, read_result=True):
    env = os.environ.copy()
    env.setdefault("POLARS_MAX_THREADS", "2")
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    run = subprocess.run(
        [sys.executable, HERE / script, *map(str, args)],
        cwd=ROOT,
        env=env,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(run.stdout) if read_result else None


def split(output):
    archive = CACHE / "outcometick/polymarket-data-samples"
    pm = CACHE / "pmdata/92fb114"
    for location in archive, pm:
        if not location.is_dir():
            raise FileNotFoundError(f"Archive missing: {location}")
    for name, flags in [
        ("october", []),
        ("phase-1500", ["--phase-ms", 1500]),
        ("hold-remainder", ["--hold-remainder"]),
    ]:
        execute(
            "outcometick/split_account.py", archive, "--output", output / name, *flags
        )
    execute("outcometick/replay.py", archive, "--output", output / "october")
    for day in ("2026-08-14", "2026-08-21"):
        for name, script in [
            ("ledger", HERE / "split/ledger_replay.py"),
            ("pm-hft", ROOT / "scripts/replay_split_queue.py"),
        ]:
            execute(
                script,
                pm,
                day,
                output / f"{name}-{day}.json",
                read_result=False,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=list(GROUPS) + ["all"], default="all")
    parser.add_argument("--output", type=Path, default=CACHE / "reruns/20261128")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    groups = GROUPS if args.group == "all" else [args.group]
    for group in groups:
        print(f"Running {group} ...", flush=True)
        if group == "split":
            split(output)
        for script in GROUPS[group]:
            result = execute(script)
            (output / (Path(script).stem + ".json")).write_text(
                json.dumps(result, indent=2, ensure_ascii=False) + "\n"
            )
    print(output)


if __name__ == "__main__":
    main()
