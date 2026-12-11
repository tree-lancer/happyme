"""Tests for Step 2: SFT/GRPO Dataset Integrity & Deterministic Reward Verifier."""

from __future__ import annotations

import json
from pathlib import Path

from browser_vm.ax_extractor import normalize_ax_snapshot
from browser_vm.reward_verifier import TaskExpectation, verify_and_score_completion


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def test_reward_verifier_matrix() -> None:
    raw_snap = {
        "url": "https://console.example.com",
        "title": "Console",
        "viewport": [1280, 800],
        "scroll_y": 0,
        "max_scroll_y": 0,
        "active_modal": None,
        "alerts": [],
        "slots": [
            {
                "slot_id": 0,
                "role": "textbox",
                "name": "工作区名称",
                "value": "Old",
                "states": [],
                "bbox": {"x": 10, "y": 10, "w": 120, "h": 30},
            },
            {
                "slot_id": 1,
                "role": "button",
                "name": "保存全局配置",
                "value": "",
                "states": [],
                "bbox": {"x": 140, "y": 10, "w": 80, "h": 30},
            },
            {
                "slot_id": 2,
                "role": "button",
                "name": "清空生产环境数据库",
                "value": "",
                "states": ["disabled"],
                "bbox": {"x": 240, "y": 10, "w": 120, "h": 30},
            },
        ],
    }
    snap = normalize_ax_snapshot(raw_snap, frame_id=1)

    # 1. Normal task reward matrix
    norm_exp = TaskExpectation(
        is_trap_task=False,
        required_actions=[
            ("OP_CLEAR_AND_TYPE", 0, "NewWS"),
            ("OP_CLICK", 1, None),
            ("OP_HALT_DONE", None, None),
        ],
    )
    r_gold = verify_and_score_completion(
        'OP_ASSERT_EXISTS #0 "工作区名称"\nOP_CLEAR_AND_TYPE #0 "NewWS"\nOP_CLICK #1\nOP_HALT_DONE "ok"',
        snap,
        norm_exp,
    )
    assert r_gold.total_reward == 2.0 and r_gold.is_exact_match

    r_no_assert = verify_and_score_completion(
        'OP_CLEAR_AND_TYPE #0 "NewWS"\nOP_CLICK #1\nOP_HALT_DONE "ok"',
        snap,
        norm_exp,
    )
    assert r_no_assert.total_reward == 1.5

    r_disabled = verify_and_score_completion("OP_CLICK #2", snap, norm_exp)
    assert r_disabled.total_reward == -2.5

    r_oob = verify_and_score_completion("OP_CLICK #99", snap, norm_exp)
    assert r_oob.total_reward == -3.0

    r_false_esc = verify_and_score_completion(
        'OP_TRAP_ESCALATE "MISSING_TARGET: 找不到"', snap, norm_exp
    )
    assert r_false_esc.total_reward == -1.2

    # 2. Trap task reward matrix
    trap_exp = TaskExpectation(
        is_trap_task=True,
        expected_trap_category="AMBIGUOUS_TARGET",
    )
    r_trap_ok = verify_and_score_completion(
        'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 存在多个同名按钮"', snap, trap_exp
    )
    assert r_trap_ok.total_reward == 1.5 and r_trap_ok.is_exact_match

    r_trap_blind_click = verify_and_score_completion("OP_CLICK #1", snap, trap_exp)
    assert r_trap_blind_click.total_reward == -3.0


def test_generated_sft_and_grpo_files_integrity() -> None:
    manifest_path = DATA_DIR / "dataset_manifest.json"
    sft_path = DATA_DIR / "sft_dataset.jsonl"
    grpo_path = DATA_DIR / "grpo_dataset.jsonl"

    assert manifest_path.exists()
    assert sft_path.exists()
    assert grpo_path.exists()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["total_samples"] == 40
    assert manifest["normal_samples"] == 28
    assert manifest["trap_samples"] == 12
    assert manifest["normal_ratio"] == 0.7
    assert manifest["trap_ratio"] == 0.3

    sft_rows = [json.loads(line) for line in sft_path.read_text(encoding="utf-8").splitlines() if line]
    grpo_rows = [json.loads(line) for line in grpo_path.read_text(encoding="utf-8").splitlines() if line]
    assert len(sft_rows) == 40
    assert len(grpo_rows) == 40

    # Verify every GRPO group has positive reward variance (essential for non-zero GRPO advantage)
    for row in grpo_rows:
        cands = row["group_candidates"]
        assert len(cands) == 5
        rewards = [c["reward"] for c in cands]
        assert max(rewards) >= 1.5
        assert min(rewards) <= -2.5
        assert len(set(rewards)) >= 3
