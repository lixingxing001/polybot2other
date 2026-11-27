"""Narrow compatibility bridge for the deployed fixed-$5 Kelly Paper campaign."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path

PREFIX = "src/polybot2other/"
# Exact deployed baseline and reviewed replacement. All other source files,
# runtime versions, model policy, signal inputs and configuration must match.
RELEASE = {
    "main_r1_execution.py": (
        "a654beaf9944c58f3064b4bc8286c10ebbf62c43e6ba327bec9c85ac4e0fe4c2",
        "3d1c3356849da4798cbf14383cc193001fb9ce84bc7983d4c432703699b14cc8"),
    "kelly_execution.py": (
        "46c4ec96f1adcbfd186a43f25b9e9a7fffebd3c535bd9ad2504db57b2234fbf3",
        "fc11d1186c4c68ff2ad48b8eca54a3dcf913ebfe46192e64d5812db42826d322"),
    "kelly_paper.py": (
        "6f9e97164a1cf7154a4e8671177bfac60ed73aa44eaf54c892964ada2a14792f",
        "d3abc89e22c5fb4d4dcf1bc8add6c4687e8ee198dbc310c898967bc365502695"),
}
SETTINGS_SHA = "5350561221e5a9219cfbd66feabe8e18bae43036ea157e58a750b11c709e6c7e"


def verify_upgrade(root, saved, current):
    error = "Frozen Kelly campaign differs from the approved Paper budget upgrade"
    original = deepcopy(current)
    hashes = original["runtime"]["source_sha256"]
    for name, (old, new) in RELEASE.items():
        if hashes.get(PREFIX + name) != new:
            raise ValueError(error)
        hashes[PREFIX + name] = old
    if hashes.pop(PREFIX + "split_settings.py", None) != SETTINGS_SHA:
        raise ValueError(error)
    verifier = hashes.pop(PREFIX + "paper_kelly_budget_policy.py", None)
    if verifier != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        raise ValueError(error)
    original_id = hashlib.sha256(json.dumps(original, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if saved.get("config_id") != original_id or any(saved.get(k) != v for k, v in original.items()):
        raise ValueError(error)
    seal = {"policy": "KELLY_PAPER_ORDER_LIMIT_V1", "campaign_id": original_id,
            "runtime": current["runtime"]}
    path = root / "paper-budget-policy.json"
    if not path.exists():
        fd, name = tempfile.mkstemp(prefix=".kelly-budget-", dir=root)
        try:
            with os.fdopen(fd, "w") as dest:
                json.dump(seal, dest, indent=2, sort_keys=True, allow_nan=False)
                dest.flush()
                os.fsync(dest.fileno())
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(name)
    if path.is_symlink() or path.stat().st_nlink != 1 or json.loads(path.read_bytes()) != seal:
        raise ValueError(error)
