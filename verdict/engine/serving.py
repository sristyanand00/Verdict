"""What the product serves: model, prompt version and decoding settings.

The one place these are set. The API (verdict.api.state), the evaluation
scripts and the prompt experiment read them from here, so an evaluation of
"the production configuration" runs exactly what users get.

    PRODUCTION_PROMPT_VERSION   prompt sent to the trained Qwen
    PRODUCTION_DECODING         temperature, top_p, max_tokens of the 8 attempts
    run_metadata(...)           what to save next to any result

Decoding, in short:

    training (GRPO)   temperature 0.9, top_p 0.95, 256 tokens. Sampling is how
                      GRPO explores; a group of identical answers teaches nothing.
    evaluation        temperature 0 (greedy), one answer per question, so the
                      score does not depend on luck.
    product           temperature 0.8, top_p 0.9, 512 tokens. The 8 attempts
                      must be able to differ, or agreement would always be 8/8.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from verdict.config import REPO_ROOT
from verdict.engine.prompts import get_version


@dataclass(frozen=True)
class Decoding:
    temperature: float
    #: None means the request leaves it out and the server's default applies
    top_p: float | None
    max_tokens: int


#: Prompt the trained Qwen is served with: the prompt it was trained on, so
#: users get the input the model learned from. VERDICT_QWEN_PROMPT_VERSION
#: overrides it. Measured on 300 BIRD dev questions, same model and greedy
#: decoding (prompt A/B report, 30 Nov 2026, in git history): qwen_v1 115/300
#: correct (38.3%) vs standard_v1 72/300 (24.0%), exact McNemar p < 0.0001.
PRODUCTION_PROMPT_VERSION = "qwen_v1"

#: The 8 attempts per question. The product already sent temperature 0.8.
#: It did not send top_p, so Ollama's default of 0.9 applied; it is now sent
#: explicitly so a different server cannot silently change it.
PRODUCTION_DECODING = Decoding(temperature=0.8, top_p=0.9, max_tokens=512)

#: One deterministic answer per question, for accuracy measurements.
GREEDY_DECODING = Decoding(temperature=0.0, top_p=None, max_tokens=PRODUCTION_DECODING.max_tokens)

#: Ollama tag of the trained model and the checkpoint it was built from.
PRODUCTION_MODEL = "verdict-qwen"
PRODUCTION_CHECKPOINT = "sft_v2/best (merged, GGUF q8_0)"


def qwen_prompt_version() -> str:
    """Prompt version for the local Qwen models.

    VERDICT_QWEN_PROMPT_VERSION, or the older VERDICT_QWEN_PROMPT_STYLE
    ("standard" / "qwen"), else PRODUCTION_PROMPT_VERSION. An unknown value
    falls back to the default rather than stopping the server.
    """
    raw = os.environ.get("VERDICT_QWEN_PROMPT_VERSION") or os.environ.get("VERDICT_QWEN_PROMPT_STYLE")
    if raw:
        try:
            return get_version(raw).name
        except ValueError:
            pass
    return PRODUCTION_PROMPT_VERSION


def git_commit() -> str:
    """Current commit, with "-dirty" when tracked files have uncommitted changes."""
    git = shutil.which("git")
    if git is None:
        return "unknown"
    try:
        sha = subprocess.run(  # noqa: S603  (fixed argv; program found by shutil.which)
            [git, "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10,
            check=False,
        ).stdout.strip()
        dirty = subprocess.run(  # noqa: S603  (fixed argv; program found by shutil.which)
            [git, "status", "--porcelain", "--untracked-files=no"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout.strip()
        return (sha or "unknown") + ("-dirty" if dirty else "")
    except (OSError, subprocess.SubprocessError):  # no git, or not a checkout
        return "unknown"


def run_metadata(
    *,
    model_name: str,
    checkpoint: str,
    prompt_version: str,
    decoding: Decoding,
    dataset: str,
    scorer_version: str,
    **extra,
) -> dict:
    """The fields saved next to every evaluation result."""
    v = get_version(prompt_version)
    return {
        "model_name": model_name,
        "checkpoint": checkpoint,
        "prompt_version": v.name,
        "prompt_fingerprint": v.fingerprint(),
        **asdict(decoding),
        "dataset": dataset,
        "scorer_version": scorer_version,
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        **extra,
    }
