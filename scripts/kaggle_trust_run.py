#!/usr/bin/env python
"""Run the trust run on Kaggle in one go: Ollama on the GPU, the served model, 300 questions.

Notebook settings: accelerator GPU (T4), internet on, and the dataset holding
verdict-qwen.gguf (the served SFT v2 model) added as input. BIRD dev is taken
from an input dataset if one holds dev.json and dev_databases/, else downloaded.

    !git clone -q -b <branch> https://github.com/sristyanand00/verdict.git /kaggle/working/verdict
    !python /kaggle/working/verdict/scripts/kaggle_trust_run.py

Steps: check the GGUF is the one the laptop serves (sha256), install and start
Ollama, build verdict-qwen from the GGUF with the export Modelfile, get BIRD
dev and check dev.json is the laptop's, then scripts/trust_run.py all.

Left in /kaggle/working: trust_eval/ (all results, REPORT.md), trust_eval.zip,
logs/. Running the notebook again with the previous output added as input is
not needed: inside one session the run resumes by itself after a crash of
this script.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

OUT = Path("/kaggle/working")
TMP = Path("/tmp")
DEV = TMP / "bird_dev"
MODEL_DIR = TMP / "model"
BIRD_URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip"
OLLAMA = "http://127.0.0.1:11434"

#: sha256 of the GGUF the laptop's Ollama serves as verdict-qwen (its blob name,
#: 30 Nov 2026). Identified as SFT v2 by greedy SQL matches (docs/TRUST-RUN.md).
SERVED_GGUF_SHA256 = "a16acd4348d8b99986ea94f77465ddc525ea06ae7b60eada3b331f372375fcad"
#: sha256 of datasets/dev.json on the laptop, which the question ids refer to.
DEV_JSON_SHA256 = "630272f2b1c44d8cef2c3b246f623355cf0bbc1e832c81061df895530dfc2f06"
#: Ollama digest of verdict-qwen on the laptop (GGUF + Modelfile parameters, GGUF's own chat template).
LAPTOP_MODEL_DIGEST = "6225e8b19087f7bec14c60fcfbb33166730cef0faa6f720ce594ea513980148e"
#: The laptop's Ollama version; tried first so sampling code is the same.
OLLAMA_VERSION = "0.40.19"


def sh(*command: str, check: bool = True, env: dict | None = None) -> int:
    print(">>>", " ".join(command), flush=True)
    return subprocess.run(command, cwd=REPO, check=check, env=env).returncode


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def find_gguf() -> Path | None:
    hits = sorted(glob.glob("/kaggle/input/**/*.gguf", recursive=True))
    named = [h for h in hits if Path(h).name == "verdict-qwen.gguf"]
    return Path((named or hits)[0]) if hits else None


def install_ollama() -> str:
    if shutil.which("ollama") is None:
        sh("bash", "-c", "apt-get -qq update >/dev/null 2>&1; apt-get -qq install -y zstd >/dev/null 2>&1; true",
           check=False)
        code = sh("bash", "-c", f"curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION={OLLAMA_VERSION} sh",
                  check=False)
        if code != 0:
            print(f"Ollama {OLLAMA_VERSION} did not install; installing the latest version instead", flush=True)
            sh("bash", "-c", "curl -fsSL https://ollama.com/install.sh | sh")
    return subprocess.run(["ollama", "--version"], capture_output=True, text=True).stdout.strip()


def start_ollama() -> None:
    env = dict(os.environ, OLLAMA_HOST="127.0.0.1:11434", OLLAMA_NUM_PARALLEL="8", OLLAMA_KEEP_ALIVE="-1")
    log = open(OUT / "logs" / "ollama.log", "ab")
    subprocess.Popen(["ollama", "serve"], env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{OLLAMA}/api/version", timeout=2) as r:
                print("Ollama up:", r.read().decode(), flush=True)
                return
        except Exception:
            time.sleep(1)
    raise SystemExit("Ollama did not start; see logs/ollama.log")


def export_modelfile(gguf_name: str) -> str:
    """The Modelfile scripts/export_model.py writes, read without importing it (it needs torch and peft)."""
    import ast

    tree = ast.parse((REPO / "scripts" / "export_model.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "MODELFILE" for t in node.targets):
            return ast.literal_eval(node.value).format(gguf=gguf_name)
    raise SystemExit("MODELFILE not found in scripts/export_model.py")


def create_model(gguf: Path) -> str:
    """Build verdict-qwen exactly as the laptop's was built; return its Ollama digest.

    The laptop's Modelfile was written by export_model.py on Windows, so its
    lines end in CRLF and the chat template Ollama stored contains "\\r\\n"
    after each role tag (training used "\\n"). Writing the same Modelfile with
    CRLF here reproduces the laptop model byte for byte (same digest), so the
    run measures what the laptop serves, this quirk included.
    """
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    link = MODEL_DIR / "verdict-qwen.gguf"
    if not link.exists():
        link.symlink_to(gguf)
    text = export_modelfile("verdict-qwen.gguf")
    (MODEL_DIR / "Modelfile").write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    print(">>> ollama create verdict-qwen (export Modelfile, CRLF line ends as on the laptop)", flush=True)
    subprocess.run(["ollama", "create", "verdict-qwen", "-f", "Modelfile"], cwd=MODEL_DIR, check=True)
    with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=10) as r:
        tags = json.loads(r.read())
    digest = next((m["digest"] for m in tags.get("models", []) if m["name"].startswith("verdict-qwen")), "")
    same = "the SAME as" if digest == LAPTOP_MODEL_DIGEST else "DIFFERENT from"
    print(f"Ollama model digest {digest}: {same} the laptop's {LAPTOP_MODEL_DIGEST[:12]}", flush=True)
    return digest


def prepare_dev() -> None:
    if (DEV / "dev_databases").is_dir() and (DEV / "dev.json").exists():
        return
    DEV.mkdir(parents=True, exist_ok=True)
    jsons = [p for p in glob.glob("/kaggle/input/**/dev.json", recursive=True) if "__MACOSX" not in p]
    dbs = [p for p in glob.glob("/kaggle/input/**/dev_databases", recursive=True) if "__MACOSX" not in p]
    if jsons and dbs and Path(jsons[0]).exists() and sha256(Path(jsons[0])) == DEV_JSON_SHA256:
        print(f"BIRD dev from the input dataset: {jsons[0]}", flush=True)
        shutil.copy(jsons[0], DEV / "dev.json")
        # Copied, not linked: SQLite may need to create files next to the database.
        shutil.copytree(dbs[0], DEV / "dev_databases")
        return
    print("BIRD dev: downloading the official archive", flush=True)
    raw = TMP / "bird_dev_raw"
    archive = TMP / "dev.zip"
    sh("curl", "-sS", "-L", "--fail", "--retry", "3", "-o", str(archive), BIRD_URL)
    zipfile.ZipFile(archive).extractall(raw)
    archive.unlink()
    inner = next(Path(p) for p in glob.glob(f"{raw}/**/dev_databases.zip", recursive=True) if "__MACOSX" not in p)
    zipfile.ZipFile(inner).extractall(inner.parent)
    inner.unlink()
    shutil.copy(next(p for p in glob.glob(f"{raw}/**/dev.json", recursive=True) if "__MACOSX" not in p),
                DEV / "dev.json")
    shutil.move(next(p for p in glob.glob(f"{raw}/**/dev_databases", recursive=True)
                     if "__MACOSX" not in p and Path(p).is_dir()), DEV / "dev_databases")


def gpu_name() -> str:
    try:
        return subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                              capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
    except Exception:
        return "no GPU found"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--allow-other-model", action="store_true",
                   help="run even if the GGUF is not the one the laptop serves (recorded in the manifest)")
    p.add_argument("--limit", type=int, default=None, help="run only this many questions (a quick check)")
    args = p.parse_args()
    (OUT / "logs").mkdir(parents=True, exist_ok=True)

    gpu = gpu_name()
    print(f"GPU: {gpu}", flush=True)
    if gpu == "no GPU found":
        print("No GPU: set Accelerator to GPU T4 in the notebook settings, then run again")
        return 1

    print("STEP 1/5 the model file", flush=True)
    gguf = find_gguf()
    if gguf is None:
        print("No .gguf in /kaggle/input: add the dataset holding verdict-qwen.gguf to the notebook")
        return 1
    digest = sha256(gguf)
    print(f"{gguf}: sha256 {digest}", flush=True)
    if digest != SERVED_GGUF_SHA256 and not args.allow_other_model:
        print("This is not the GGUF the laptop serves (sha256 differs). Add the right file, or pass "
              "--allow-other-model to measure this file instead (the result then describes this file).")
        return 1

    print("STEP 2/5 packages and Ollama", flush=True)
    # The packages only, not the project: pyproject.toml allows Python < 3.13 and
    # Kaggle runs 3.13. The scripts import the repo from its folder.
    sh(sys.executable, "-m", "pip", "install", "-q", "sqlglot>=25.0", "python-dotenv", "bcrypt", "fastapi",
       "python-multipart", "psutil", "scikit-learn", "pandas", "numpy", "openpyxl")
    install_ollama()
    start_ollama()
    with urllib.request.urlopen(f"{OLLAMA}/api/version", timeout=5) as r:
        version = "Ollama " + json.loads(r.read()).get("version", "?")
    print(version, flush=True)
    model_digest = create_model(gguf)
    if model_digest != LAPTOP_MODEL_DIGEST and not args.allow_other_model:
        print("The Ollama model is not built like the laptop's (digest differs). Stopping; pass "
              "--allow-other-model to run anyway (the manifest records the digest).")
        return 1

    print("STEP 3/5 BIRD dev", flush=True)
    prepare_dev()
    if sha256(DEV / "dev.json") != DEV_JSON_SHA256:
        print("dev.json differs from the laptop's copy; the question ids would point at other questions. Stopping.")
        return 1

    print("STEP 4/5 the trust run", flush=True)
    env = dict(os.environ, VERDICT_DATA_ROOT=str(DEV), VERDICT_QWEN_URL=f"{OLLAMA}/v1",
               VERDICT_QWEN_MODEL="verdict-qwen", VERDICT_QWEN_BASE_MODEL="off", VERDICT_QWEN_MAX_PARALLEL="8",
               VERDICT_APP_DB=str(TMP / "app.db"), PYTHONUNBUFFERED="1")
    run_dir = OUT / "trust_eval"
    command = [sys.executable, "scripts/train_run.py", str(OUT / "logs" / "trust_run.log"),
               "python", "scripts/trust_run.py", "run" if args.limit else "all", "--out", str(run_dir),
               "--model-file-sha256", digest, "--machine", f"Kaggle, {gpu}, {version}"]
    if args.limit:
        command += ["--limit", str(args.limit)]
    code = sh(*command, check=False, env=env)

    print("STEP 5/5 zip the results", flush=True)
    if run_dir.is_dir():
        shutil.make_archive(str(OUT / "trust_eval"), "zip", run_dir)
        print(f"Saved {OUT / 'trust_eval.zip'}", flush=True)
        report = run_dir / "REPORT.md"
        if report.exists():
            print(report.read_text(encoding="utf-8"), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
