"""CLI Runner for Zero-Shot & Few-Shot Baseline Evaluation with Human-Readable Browser Execution Logs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from browser_vm.inference_eval import TinyCompilerEngine, run_live_browser_evaluation


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Run Browser Micro-VM Baseline Evaluation")
    parser.add_argument(
        "--model-path",
        type=str,
        default=str(root / "models" / "Qwen--Qwen3-0.6B"),
    )
    parser.add_argument("--adapter-path", type=str, default=None)
    parser.add_argument(
        "--modes",
        nargs="+",
        default=["zero_shot", "few_shot"],
        choices=["zero_shot", "few_shot"],
    )
    parser.add_argument("--limit", type=int, default=0, help="0 means all 40 cases")
    args = parser.parse_args()

    sft_path = root / "data" / "sft_dataset.jsonl"
    sft_rows = [
        json.loads(line)
        for line in sft_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.limit > 0:
        # Pick balanced normal + trap subset if limit specified
        normals = [r for r in sft_rows if not r["is_trap"]][: int(args.limit * 0.7)]
        traps = [r for r in sft_rows if r["is_trap"]][: args.limit - len(normals)]
        sft_rows = normals + traps

    print(f"[Eval] Loading model from {args.model_path} ...", flush=True)
    engine = TinyCompilerEngine(model_path=args.model_path, adapter_path=args.adapter_path)
    print(f"[Eval] Model loaded on device={engine.device}", flush=True)

    logs_dir = root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    summary_all = {}

    for mode in args.modes:
        print(f"[Eval] Running live headless browser evaluation for mode={mode} ({len(sft_rows)} cases)...", flush=True)
        metrics, traces, readable_md = run_live_browser_evaluation(
            engine=engine,
            sft_rows=sft_rows,
            targets_dir=root / "targets",
            mode=mode,
            constrain_slots=True,
        )
        summary_all[mode] = metrics
        log_file = logs_dir / f"eval_{mode}_readable.md"
        log_file.write_text(readable_md, encoding="utf-8")
        print(f"[Eval] Saved human-readable trace log -> {log_file}", flush=True)
        print(json.dumps(metrics, ensure_ascii=False, indent=2), flush=True)

    summary_file = logs_dir / "baseline_summary.json"
    summary_file.write_text(json.dumps(summary_all, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
