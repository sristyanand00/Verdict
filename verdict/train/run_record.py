"""What a training run saves about how it was made.

    record = training_record("sft", args, data_files={"train_all.json": path}, reward=None)
    save_record(record, checkpoint_dir)        -> <checkpoint_dir>/run_record.json

Evaluation results already save the code version, prompt, scorer, data and
model (verdict.engine.serving.run_metadata). Training saves the same kind of
record, so every model in results/models.json can be traced to the exact code,
prompt, reward and data that made it:

    git_commit        the code ("-dirty" when tracked files had uncommitted changes)
    prompt_version    and its fingerprint (verdict.engine.prompts)
    reward            GRPO's reward scheme, its values and the query timeout
    data              sha256 and size of each data file
    seeds             training seed and the train/validation split seed
    environment       Python, torch, transformers, peft versions, GPU name
    command           the exact command line
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

RECORD_FILE = "run_record.json"


def file_fingerprint(path: str | Path) -> dict:
    """sha256 and size of a file, or a note when it is missing."""
    p = Path(path)
    if not p.is_file():
        return {"path": str(p), "sha256": None, "note": "missing"}
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return {"path": str(p), "sha256": h.hexdigest(), "bytes": p.stat().st_size}


def environment() -> dict:
    """Library versions and the GPU, as far as they can be read."""
    env: dict[str, str | None] = {"python": sys.version.split()[0], "platform": platform.platform()}
    for name in ("torch", "transformers", "peft"):
        try:
            env[name] = __import__(name).__version__
        except (ImportError, AttributeError):
            env[name] = None
    try:
        import torch

        env["gpu"] = torch.cuda.get_device_name(0) if torch.cuda.is_available() else None
    except (ImportError, RuntimeError, OSError):
        env["gpu"] = None
    return env


def training_record(
    kind: str,
    args,
    *,
    data_files: dict[str, str | Path],
    reward: dict | None = None,
    prompt_version: str | None = None,
) -> dict:
    """The record for one training run. ``args`` is the argparse namespace of the script."""
    from verdict.engine.prompts import get_version
    from verdict.engine.serving import git_commit
    from verdict.train.data_prep import TRAINING_PROMPT_VERSION

    v = get_version(prompt_version or TRAINING_PROMPT_VERSION)
    settings = {k: (str(val) if isinstance(val, Path) else val) for k, val in vars(args).items()}
    return {
        "kind": kind,
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        "prompt_version": v.name,
        "prompt_fingerprint": v.fingerprint(),
        "reward": reward,
        "seeds": {"seed": settings.get("seed"), "split_seed": settings.get("split_seed")},
        "base_or_start": {"model": settings.get("model"),
                          "init_adapter": settings.get("init_adapter") or settings.get("resume")},
        "data": {name: file_fingerprint(path) for name, path in data_files.items()},
        "environment": environment(),
        "command": " ".join([Path(sys.argv[0]).name, *sys.argv[1:]]),
        "settings": settings,
    }


def save_record(record: dict, checkpoint_dir: str | Path) -> Path:
    """Write the record next to the checkpoints, so it travels with the adapter."""
    out = Path(checkpoint_dir) / RECORD_FILE
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return out


def grpo_reward(scheme: str, timeout_s: float) -> dict:
    """GRPO's reward setting as saved in the record."""
    from verdict.train.reward import REWARD_SCHEMES

    return {"scheme": scheme, "values": dict(REWARD_SCHEMES[scheme]), "query_timeout_s": timeout_s}
