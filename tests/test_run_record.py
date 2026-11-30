"""Training runs save how they were made: code, prompt, reward, data, seeds, environment."""

import hashlib
import json
from argparse import Namespace
from pathlib import Path

from verdict.train.run_record import RECORD_FILE, grpo_reward, save_record, training_record


def test_record_holds_code_prompt_reward_data_and_seeds(tmp_path):
    data = tmp_path / "train_all.json"
    data.write_text('[{"question": "q"}]', encoding="utf-8")
    args = Namespace(model="Qwen/Qwen2.5-Coder-1.5B-Instruct", seed=42, split_seed=0, lr=1e-5,
                     init_adapter=Path("sft_v2/best"), checkpoint_dir=str(tmp_path / "ckpt"))
    rec = training_record("grpo", args, data_files={"train_all.json": data, "gone": tmp_path / "missing.json"},
                          reward=grpo_reward("sparse", 5.0))

    assert rec["kind"] == "grpo"
    assert rec["git_commit"]  # a sha, "-dirty" sha, or "unknown" outside git
    assert rec["prompt_version"] == "qwen_v1" and len(rec["prompt_fingerprint"]) == 12
    assert rec["reward"] == {"scheme": "sparse", "values": {"correct": 1.0, "wrong": 0.1, "failed": 0.0},
                             "query_timeout_s": 5.0}
    assert rec["seeds"] == {"seed": 42, "split_seed": 0}
    assert rec["base_or_start"]["init_adapter"].replace("\\", "/") == "sft_v2/best"
    assert rec["data"]["train_all.json"]["sha256"] == hashlib.sha256(data.read_bytes()).hexdigest()
    assert rec["data"]["gone"]["sha256"] is None and rec["data"]["gone"]["note"] == "missing"
    assert "python" in rec["environment"]
    json.dumps(rec)  # everything in it can be saved


def test_record_is_saved_next_to_the_checkpoints(tmp_path):
    out = save_record({"kind": "sft"}, tmp_path / "ckpt")
    assert out == tmp_path / "ckpt" / RECORD_FILE
    assert json.loads(out.read_text(encoding="utf-8")) == {"kind": "sft"}


def test_model_registry_names_a_source_and_says_unknown_instead_of_guessing():
    path = Path(__file__).resolve().parent.parent / "results" / "models.json"
    models = json.loads(path.read_text(encoding="utf-8"))["models"]
    assert {m["id"] for m in models} >= {"qwen-1.5b-base", "sft_v2", "grpo_v1", "grpo_v2"}
    for m in models:
        assert m["made_by"]
        for score in m.get("scores", []):
            assert score.get("source"), f"{m['id']}: a score without a source"
        if m["id"] != "qwen-1.5b-base":
            # Every trained model states its code version, even when it is "unknown".
            assert m.get("code_version"), f"{m['id']}: code_version missing"
