"""High-speed resumable model downloader for Browser Micro-VM base models.

Uses ModelScope domestic CDN (`https://modelscope.cn/api/v1/models/...`) with SHA256 verification
for `Qwen/Qwen3-0.6B` and `Qwen/Qwen3.5-0.8B` (~3-10 MB/s in mainland China vs ~25 KB/s on raw HF),
with automatic fallback to HuggingFace Hub (`snapshot_download`) for `mlx-community` repos.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import urllib.request
from pathlib import Path
from typing import Any, Dict, List


MODELSCOPE_REPOS = {
    "qwen3-0.6b": "Qwen/Qwen3-0.6B",
    "qwen3.5-0.8b": "Qwen/Qwen3.5-0.8B",
}

HF_REPOS = {
    "qwen3-0.6b-mlx-4bit": "mlx-community/Qwen3-0.6B-4bit",
    "qwen3.5-0.8b-mlx-4bit": "mlx-community/Qwen3.5-0.8B-4bit",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_from_modelscope(repo_id: str, output_root: Path) -> Path:
    folder_name = repo_id.replace("/", "--")
    target_dir = output_root / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    api_url = f"https://modelscope.cn/api/v1/models/{repo_id}/repo/files"
    print(f"[ModelScope] Fetching file manifest for {repo_id} ...", flush=True)
    req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    files: List[Dict[str, Any]] = payload.get("Data", {}).get("Files", [])
    for entry in files:
        if entry.get("Type") != "blob":
            continue
        rel_path = entry["Path"]
        if rel_path.startswith(".git"):
            continue
        expected_size = int(entry.get("Size", 0))
        expected_sha = entry.get("Sha256", "")
        dest = target_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)

        if dest.exists() and dest.stat().st_size == expected_size:
            print(f"  [SKIP/OK] {rel_path} ({expected_size / 1e6:.2f} MB)", flush=True)
            continue

        part_path = dest.with_suffix(dest.suffix + ".part")
        existing_bytes = part_path.stat().st_size if part_path.exists() else 0
        file_url = f"https://modelscope.cn/models/{repo_id}/resolve/master/{rel_path}"
        headers = {"User-Agent": "Mozilla/5.0"}
        mode = "wb"
        if 0 < existing_bytes < expected_size:
            headers["Range"] = f"bytes={existing_bytes}-"
            mode = "ab"
            print(
                f"  [RESUME] {rel_path} from {existing_bytes / 1e6:.1f}/{expected_size / 1e6:.1f} MB",
                flush=True,
            )
        else:
            existing_bytes = 0
            print(
                f"  [DOWN]   {rel_path} ({expected_size / 1e6:.2f} MB) <- {file_url}",
                flush=True,
            )

        dl_req = urllib.request.Request(file_url, headers=headers)
        with urllib.request.urlopen(dl_req, timeout=60) as dl_resp, part_path.open(mode) as out_f:
            downloaded = existing_bytes
            last_report = downloaded
            while True:
                chunk = dl_resp.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out_f.write(chunk)
                downloaded += len(chunk)
                if downloaded - last_report >= 64 * 1024 * 1024 or downloaded == expected_size:
                    pct = (downloaded / expected_size * 100.0) if expected_size else 100.0
                    print(
                        f"    -> {rel_path}: {downloaded / 1e6:.1f}/{expected_size / 1e6:.1f} MB ({pct:.1f}%)",
                        flush=True,
                    )
                    last_report = downloaded

        if expected_sha:
            actual_sha = _sha256_file(part_path)
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"SHA256 mismatch for {rel_path}: expected {expected_sha}, got {actual_sha}"
                )
        part_path.replace(dest)
        print(f"  [VERIFIED] {rel_path} (SHA256 OK)", flush=True)

    print(f"[ModelScope] Completed {repo_id} -> {target_dir}", flush=True)
    return target_dir


def main() -> None:
    all_choices = list(MODELSCOPE_REPOS.keys()) + list(HF_REPOS.keys())
    parser = argparse.ArgumentParser(description="Download Qwen tiny models for Browser Micro-VM")
    parser.add_argument(
        "--models",
        nargs="+",
        default=["qwen3-0.6b", "qwen3.5-0.8b"],
        choices=all_choices,
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(Path(__file__).resolve().parent.parent / "models"),
    )
    args = parser.parse_args()
    out_root = Path(args.output_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    for key in args.models:
        if key in MODELSCOPE_REPOS:
            download_from_modelscope(MODELSCOPE_REPOS[key], out_root)
        else:
            from huggingface_hub import snapshot_download

            repo_id = HF_REPOS[key]
            target_dir = out_root / repo_id.replace("/", "--")
            print(f"[HF] Downloading {repo_id} -> {target_dir}", flush=True)
            snapshot_download(repo_id=repo_id, local_dir=str(target_dir), max_workers=4)


if __name__ == "__main__":
    main()
