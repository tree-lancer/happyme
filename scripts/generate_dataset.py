"""CLI Runner to generate verified SFT & GRPO datasets for Browser Micro-VM."""

from __future__ import annotations

import json
from pathlib import Path

from browser_vm.data_gen import generate_sft_and_grpo_datasets


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    targets_dir = root / "targets"
    output_dir = root / "data"
    manifest = generate_sft_and_grpo_datasets(targets_dir=targets_dir, output_dir=output_dir)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
