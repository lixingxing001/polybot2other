"""Replay the frozen paper-strategy studies from their local historical inputs."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = ROOT / "data/backtest-cache"
PMDATA = CACHE / "pmdata/92fb114"
EXTERNAL = CACHE / "optimization-20261129/external-direction"
ARCHIVE = CACHE / "outcometick/polymarket-data-samples"
GROUPS = {
    "tail": [
        ("tail/patient.py", "train"),
        ("tail/patient.py", "test"),
        ("tail/patient.py", "spring", "--input", HERE / "tail/tail-extended.json.gz"),
        ("tail/patient.py", "all"),
        ("tail/archive_winter.py",),
        ("tail/archive_winter.py", "--fine"),
        ("tail/exit_patient.py", "all"),
        (
            "tail/exit_patient.py",
            "all",
            "--winter",
            HERE / "tail/winter-fine-input.json.gz",
            "--output-tag",
            "fine",
        ),
        ("tail/validation.py",),
        ("tail/verify_framework.py",),
    ],
    "consensus": [
        ("consensus/study.py", "train"),
        ("consensus/confirmed.py",),
        ("consensus/study.py", "october"),
        ("consensus/confirmation.py", "dev"),
        ("consensus/confirmation.py", "test"),
        ("consensus/confirmation.py", "october"),
        ("consensus/verify_framework.py",),
    ],
    "direction": [
        ("direction/study.py", "dev"),
        ("direction/study.py", "test", "A"),
        (
            "direction/study.py",
            "external",
            "A",
            "--snapshots",
            EXTERNAL / "direction-input.jsonl.gz",
            "--spot",
            EXTERNAL / "spot.csv.gz",
            "--fees",
            ".07",
        ),
        ("direction/verify_framework.py",),
    ],
    "kelly": [
        ("kelly/study.py", "train"),
        ("calibrated/study.py", "test"),
        ("calibrated/verify.py",),
    ],
    "split": [
        ("split/chain_settlements.py", PMDATA, "replay"),
        ("split/paired_cross.py", ARCHIVE),
        ("split-cross/october.py",),
    ],
    "events": [
        ("events/settle_pairs.py",),
        ("events/holdout.py",),
        ("events/price_band.py",),
        ("events/threshold.py",),
        ("events/single.py", "develop"),
    ],
    "main": [("main/study.py", "dev"), ("main/study.py", "test"), ("main/verify.py",)],
    "copy": [
        ("../strategy-backtest-20261128/run.py", "--group", "copy"),
        ("copy/fixed.py",),
    ],
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=(*GROUPS, "all"), default="all")
    parser.add_argument(
        "--verbose", action="store_true", help="Print the full per-study ledger output"
    )
    args = parser.parse_args()
    selected = GROUPS if args.group == "all" else {args.group: GROUPS[args.group]}
    env = os.environ.copy()
    env.setdefault("POLARS_MAX_THREADS", "3")
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), env.get("PYTHONPATH", "")))
    for group, commands in selected.items():
        for script, *flags in commands:
            print(f"[{group}] {script} {' '.join(map(str, flags))}", flush=True)
            subprocess.run(
                [sys.executable, HERE / script, *flags],
                cwd=ROOT,
                env=env,
                check=True,
                stdout=None if args.verbose else subprocess.DEVNULL,
            )
    print(f"Completed {len(selected)} groups. Results: {HERE}")


if __name__ == "__main__":
    main()
