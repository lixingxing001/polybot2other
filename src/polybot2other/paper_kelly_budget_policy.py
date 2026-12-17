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
OLD_VERIFIER = "39416b7db9fad1b7fb22b13fce58ea78bd16f1390cd6eca0089f7e7a0d981e7e"
MODEL_RELEASE = ("2c26d1afa2ee570f2908c5bf4745ffc02ef98ff705713d72df74526fc3ca011d",
                 "72f9c0dab93fc2a4b70c39c88516d802e38607b34a36d250ac896bdfbea198fb")
PROBABILITY_VERIFIER = "7b440081b0abf14a7ef9d96f9c1d675d39c00a0fd6b63532ac6ceaf61fb29b44"
ENTRY_RELEASE = {
    "kelly_paper.py": ("5e6681859840696ecc34a1e0bfd6e929ecfdb2de3acaa5565c739c362fdf6093",
                       "a36c16929d76038c30f95bd3cfae0875282373a7c44ae16a287e436adafa9177"),
    "kelly_execution.py": (RELEASE["kelly_execution.py"][1],
                           "f8f9360563eb4a741a2f6031bd012ffc602607157e6c81099ffa53548268745d"),
    "kelly_web.py": ("76254ded725a879416babe61906ad63e2298578e1bd0d9def5c0bc5fe09ec6f4",
                     "13ddae466999847924d2962dfc14617af63ca5a3a49d07c4658b55b78d9edee6"),
    "kelly_entry.py": (None, "8c5be6fb382ef990016d98dc66a4ffe43b16a40bc4b89542b7ac21fc960664ec"),
    "main_r1_feed.py": (None, "9d4e4309550fa56215c7f535298d14d30ab0cc0afc94a58473069f54603c4e77"),
}


PULLBACK_VERIFIER = "77a1f6b14cc96d0acdd69639e9b7d04ba92236e6e6518262ad24a8a91a8b4a3b"
SPOT_RELEASE = {
    "kelly_entry.py": "39d01d487ab881b4825e18e9d323d54ff7c1f641d19722f7fdc0db1f44abb30e",
    "kelly_paper.py": "282b2f9c6834acedf4ac9af23ef51441f33843adacb8c9660cf32457a182e15a",
    "kelly_web.py": "81aea8d1193d88a5ef17c0ff63fcc9390a34a0e3fae62bd76d95cb566bc35746",
}

SPOT_VERIFIER = "4229d3bd52d1fe23828e1632cd9b81306c8857b7e6760b86f4cc0224a7a6c560"
SHADOW_RELEASE = {
    "kelly_paper.py": "af46d48f629c9ff6e58e6c1f8fa6515ba600dbcd02b28aa986f7d26fa61b83a0",
    "kelly_web.py": "3eb58c044ffcf05057433fd4d96b0febe53678df3364f24af8ab138a2f77eb70",
    "kelly_pullback_shadow.py": "1d3d70a10562b9901a9d1bc9a5f0cf2cd23eb4c410a8bf53467d01b3ee09c77a",
}

def verify_upgrade(root, saved, current):
    verifier = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if current.get("shadow_policy") == "paired-pullback-repricing-v1":
        before = deepcopy(current)
        del before["shadow_policy"]
        hashes = before["runtime"]["source_sha256"]
        if hashes.get(PREFIX+"paper_kelly_budget_policy.py") != verifier:
            raise ValueError("Frozen Kelly comparison verifier differs")
        for name, reviewed in SHADOW_RELEASE.items():
            if hashes.get(PREFIX+name) != reviewed:
                raise ValueError("Frozen Kelly comparison differs: "+name)
            if name in SPOT_RELEASE:
                hashes[PREFIX+name] = SPOT_RELEASE[name]
            else:
                del hashes[PREFIX+name]
        hashes[PREFIX+"paper_kelly_budget_policy.py"] = SPOT_VERIFIER
        if saved.get("config_id") != _digest(before) or any(saved.get(k) != v for k, v in before.items()):
            _verify_spot(root, saved, before, SPOT_VERIFIER)
        _seal(root/"paper-pullback-shadow-policy.json", {"policy": current["shadow_policy"],
              "campaign_id": saved["config_id"], "runtime": current["runtime"]})
        return
    _verify_spot(root, saved, current, verifier)


def _verify_spot(root, saved, current, verifier):
    if current.get("opportunity_policy") == "first-main-signal-with-spot-confirmed-pullback-v3":
        before = deepcopy(current)
        hashes = before["runtime"]["source_sha256"]
        if hashes.get(PREFIX+"paper_kelly_budget_policy.py") != verifier:
            raise ValueError("Frozen Kelly spot policy verifier differs")
        for name, reviewed in SPOT_RELEASE.items():
            if hashes.get(PREFIX+name) != reviewed:
                raise ValueError("Frozen Kelly spot policy differs: "+name)
            hashes[PREFIX+name] = ENTRY_RELEASE[name][1]
        hashes[PREFIX+"paper_kelly_budget_policy.py"] = PULLBACK_VERIFIER
        before["opportunity_policy"] = "first-main-signal-with-bounded-pullback-v2"
        if saved.get("config_id") != _digest(before) or any(saved.get(k) != v for k, v in before.items()):
            _verify_entry(root, saved, before, PULLBACK_VERIFIER)
        _seal(root/"paper-spot-entry-policy.json", {"policy": current["opportunity_policy"],
              "campaign_id": saved["config_id"], "runtime": current["runtime"]})
        return
    _verify_entry(root, saved, current, verifier)


def _verify_entry(root, saved, current, verifier):
    if current.get("opportunity_policy") == "first-main-signal-with-bounded-pullback-v2":
        before = deepcopy(current)
        hashes = before["runtime"]["source_sha256"]
        if hashes.get(PREFIX+"paper_kelly_budget_policy.py") != verifier:
            raise ValueError("Frozen Kelly entry verifier differs")
        for name, (old, new) in ENTRY_RELEASE.items():
            key = PREFIX+name
            if hashes.get(key) != new:
                raise ValueError("Frozen Kelly entry runtime differs: "+name)
            if old is not None:
                hashes[key] = old
            elif name != "main_r1_feed.py" or key not in saved["runtime"]["source_sha256"]:
                del hashes[key]
        hashes[PREFIX+"paper_kelly_budget_policy.py"] = PROBABILITY_VERIFIER
        before["opportunity_policy"] = "first-qualified-main-frame-per-market-v1"
        if any(saved.get(k) != v for k, v in before.items()) or saved.get("config_id") != _digest(before):
            _verify_probability(root, saved, before, PROBABILITY_VERIFIER)
        _seal(root/"paper-entry-policy.json", {"policy": current["opportunity_policy"],
              "campaign_id": saved["config_id"], "runtime": current["runtime"]})
        return
    _verify_probability(root, saved, current, verifier)


def _verify_probability(root, saved, current, verifier):
    from .kelly_model import LEGACY_VERSION, POLICY_VERSION
    if current["model_policy"] == POLICY_VERSION and saved.get("model_policy") == LEGACY_VERSION:
        before = deepcopy(current)
        hashes = before["runtime"]["source_sha256"]
        if hashes.get(PREFIX+"kelly_model.py") != MODEL_RELEASE[1] or hashes.get(PREFIX+"paper_kelly_budget_policy.py") != verifier:
            raise ValueError("Frozen Kelly probability runtime differs")
        if hashes.get(PREFIX+"kelly_paper.py") != "5e6681859840696ecc34a1e0bfd6e929ecfdb2de3acaa5565c739c362fdf6093":
            raise ValueError("Frozen Kelly runner differs")
        before["model_policy"] = LEGACY_VERSION
        hashes[PREFIX+"kelly_paper.py"] = RELEASE["kelly_paper.py"][1]
        hashes[PREFIX+"kelly_model.py"] = MODEL_RELEASE[0]
        hashes[PREFIX+"paper_kelly_budget_policy.py"] = OLD_VERIFIER
        if any(saved.get(k) != v for k, v in before.items()) or saved.get("config_id") != _digest(before):
            _verify_budget(root, saved, before, OLD_VERIFIER)
        _seal(root / "paper-probability-policy.json",
              {"policy": POLICY_VERSION, "campaign_id": saved["config_id"], "runtime": current["runtime"]})
        return
    _verify_budget(root, saved, current, verifier)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _verify_budget(root, saved, current, verifier_sha):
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
    if verifier != verifier_sha:
        raise ValueError(error)
    original_id = _digest(original)
    if saved.get("config_id") != original_id or any(saved.get(k) != v for k, v in original.items()):
        raise ValueError(error)
    seal = {"policy": "KELLY_PAPER_ORDER_LIMIT_V1", "campaign_id": original_id,
            "runtime": current["runtime"]}
    _seal(root / "paper-budget-policy.json", seal)


def _seal(path, seal):
    if not path.exists():
        fd, name = tempfile.mkstemp(prefix=".kelly-policy-", dir=path.parent)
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
        raise ValueError("Frozen Kelly policy seal differs")
