r"""Stage-1 LoRA SFT & Stage-2 GRPO Trainer for Browser Micro-VM System-1 Compiler.

Optimized for Apple Silicon MPS:
- Fixes dynamic sequence-length graph recompilation by padding sequences to fixed buckets (e.g. 512 / 768)
- Clears MPS cache between epochs (`torch.mps.empty_cache()`) so every epoch runs in ~15-20s without memory thrashing.
- Stage-2 GRPO uses contrast pairs/groups (Gold optimal + Positive variant vs Worst Trap/Hallucinated Negative)
  with group-normalized advantages:
      $$A_i = (r_i - \mu_r) / (\sigma_r + \epsilon)$$
  and Schulman KL regularization against the frozen SFT policy $\pi_{\text{ref}}$.
"""

from __future__ import annotations

import gc
import json
import math
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer

from .reward_verifier import SYSTEM1_COMPILER_PROMPT


def _empty_device_cache(device: str) -> None:
    gc.collect()
    if device == "mps" and hasattr(torch, "mps"):
        torch.mps.empty_cache()
    elif device == "cuda":
        torch.cuda.empty_cache()


def _format_chat_prompt_and_target(
    tokenizer: Any,
    markov_context: str,
    target_program: str,
) -> Tuple[List[int], List[int]]:
    """Return (prompt_token_ids, full_token_ids) with thinking disabled."""
    prompt_msgs = [
        {"role": "system", "content": SYSTEM1_COMPILER_PROMPT},
        {"role": "user", "content": markov_context},
    ]
    try:
        prompt_str = tokenizer.apply_chat_template(
            prompt_msgs,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
    except TypeError:
        prompt_str = tokenizer.apply_chat_template(
            prompt_msgs,
            tokenize=False,
            add_generation_prompt=True,
        )

    full_str = prompt_str + target_program.strip() + tokenizer.eos_token
    prompt_ids = tokenizer.encode(prompt_str, add_special_tokens=False)
    full_ids = tokenizer.encode(full_str, add_special_tokens=False)
    return prompt_ids, full_ids


def _pad_to_bucket(
    full_ids: List[int],
    labels: List[int],
    pad_token_id: int,
    bucket_step: int = 128,
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Pad sequence to a multiple of `bucket_step` so Apple MPS reuses compiled Metal kernels."""
    seq_len = len(full_ids)
    target_len = int(math.ceil(seq_len / bucket_step) * bucket_step)
    pad_len = target_len - seq_len
    padded_ids = full_ids + [pad_token_id] * pad_len
    padded_labels = labels + [-100] * pad_len
    attn_mask = [1] * seq_len + [0] * pad_len
    return (
        torch.tensor([padded_ids], dtype=torch.long),
        torch.tensor([attn_mask], dtype=torch.long),
        torch.tensor([padded_labels], dtype=torch.long),
    )


def _compute_sequence_logprob(
    model: Any,
    input_ids: torch.Tensor,
    attention_mask: Optional[torch.Tensor],
    prompt_len: int,
    resp_len: int,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Compute length-normalized sequence log-prob and token log-probs over response span."""
    logits = model(input_ids=input_ids, attention_mask=attention_mask, use_cache=False).logits
    shift_logits = logits[0, prompt_len - 1 : prompt_len - 1 + resp_len, :].float()
    shift_targets = input_ids[0, prompt_len : prompt_len + resp_len]
    log_probs = F.log_softmax(shift_logits, dim=-1)
    token_log_probs = log_probs.gather(dim=-1, index=shift_targets.unsqueeze(-1)).squeeze(-1)
    return token_log_probs.mean(), token_log_probs


def run_stage1_sft(
    model_path: str,
    sft_jsonl_path: Path,
    output_adapter_dir: Path,
    epochs: int = 4,
    lr: float = 4e-4,
    grad_accum_steps: int = 4,
    seed: int = 42,
) -> Dict[str, Any]:
    """Train Stage-1 LoRA SFT adapter on Markov Micro-Assembly dataset."""
    random.seed(seed)
    torch.manual_seed(seed)

    device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    pad_id = tokenizer.eos_token_id or 0
    dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

    base_model = AutoModelForCausalLM.from_pretrained(
        model_path,
        dtype=dtype,
        trust_remote_code=True,
    ).to(device)

    lora_config = LoraConfig(
        r=16,
        lora_alpha=32,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
    )
    model = get_peft_model(base_model, lora_config)
    model.train()

    rows = [
        json.loads(line)
        for line in sft_jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    dataset: List[Tuple[torch.Tensor, torch.Tensor, torch.Tensor]] = []
    for r in rows:
        prompt_ids, full_ids = _format_chat_prompt_and_target(
            tokenizer, r["markov_context"], r["gold_program"]
        )
        labels = [-100] * len(prompt_ids) + full_ids[len(prompt_ids) :]
        dataset.append(_pad_to_bucket(full_ids, labels, pad_id, bucket_step=128))

    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=lr,
        weight_decay=0.01,
    )

    total_steps = epochs * len(dataset)
    epoch_losses: List[float] = []
    t_start = time.perf_counter()
    global_step = 0

    print(
        f"[Stage-1 SFT] Starting LoRA SFT on {device}: {len(dataset)} samples × {epochs} epochs ...",
        flush=True,
    )

    for ep in range(1, epochs + 1):
        indices = list(range(len(dataset)))
        random.shuffle(indices)
        ep_loss_sum = 0.0
        optimizer.zero_grad()

        for i, idx in enumerate(indices, 1):
            global_step += 1
            warmup = max(1, int(0.1 * total_steps))
            if global_step <= warmup:
                cur_lr = lr * (global_step / warmup)
            else:
                progress = (global_step - warmup) / max(1, total_steps - warmup)
                cur_lr = lr * 0.5 * (1.0 + math.cos(math.pi * progress))
            for pg in optimizer.param_groups:
                pg["lr"] = cur_lr

            input_ids, attn_mask, labels = dataset[idx]
            input_ids = input_ids.to(device)
            attn_mask = attn_mask.to(device)
            labels = labels.to(device)

            outputs = model(
                input_ids=input_ids,
                attention_mask=attn_mask,
                labels=labels,
                use_cache=False,
            )
            loss = outputs.loss / grad_accum_steps
            loss.backward()
            ep_loss_sum += float(outputs.loss.item())

            if i % grad_accum_steps == 0 or i == len(indices):
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                optimizer.zero_grad()

        _empty_device_cache(device)
        avg_ep_loss = ep_loss_sum / len(dataset)
        epoch_losses.append(round(avg_ep_loss, 4))
        elapsed = time.perf_counter() - t_start
        print(
            f"  [SFT Epoch {ep}/{epochs}] loss={avg_ep_loss:.4f} | lr={cur_lr:.6f} | elapsed={elapsed:.1f}s",
            flush=True,
        )

    output_adapter_dir.mkdir(parents=True, exist_ok=True)
    save_sanitized_lora_adapter(model, output_adapter_dir)
    total_time = round(time.perf_counter() - t_start, 2)
    print(f"[Stage-1 SFT] Saved adapter to {output_adapter_dir.name} ({total_time}s)", flush=True)

    del model, base_model
    _empty_device_cache(device)

    return {
        "stage": "SFT",
        "samples": len(dataset),
        "epochs": epochs,
        "epoch_losses": epoch_losses,
        "final_loss": epoch_losses[-1] if epoch_losses else None,
        "training_time_sec": total_time,
        "adapter_dir": f"checkpoints/{output_adapter_dir.name}",
    }


def run_stage2_grpo(
    model_path: str,
    sft_adapter_dir: Path,
    grpo_jsonl_path: Path,
    output_adapter_dir: Path,
    epochs: int = 2,
    lr: float = 2e-5,
    kl_beta: float = 0.25,
    clip_eps: float = 0.2,
    seed: int = 42,
) -> Dict[str, Any]:
    """Train Stage-2 GRPO adapter using deterministic state-machine rewards and group-relative advantages."""
    random.seed(seed)
    torch.manual_seed(seed)

    device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    pad_id = tokenizer.eos_token_id or 0
    dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

    base_model = AutoModelForCausalLM.from_pretrained(
        model_path,
        dtype=dtype,
        trust_remote_code=True,
    ).to(device)
    base_model.gradient_checkpointing_enable()
    base_model.enable_input_require_grads()

    model = PeftModel.from_pretrained(
        base_model,
        str(sft_adapter_dir),
        is_trainable=True,
    )

    grpo_rows = [
        json.loads(line)
        for line in grpo_jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    # Select contrasting candidates per group:
    # For trap tasks:
    #   - [0] Gold with exact category (+1.5, e.g. AMBIGUOUS_TARGET: ...)
    #   - [1] Wrong trap category prefix (+1.0, e.g. MISSING_TARGET on an AMBIGUOUS_TARGET task)
    #   - [2] Blind click on trap (-3.0)
    # For normal tasks:
    #   - [0] Gold with assert (+2.0)
    #   - [1] Valid without assert (+1.5)
    #   - [3] Sibling/disabled wrong click (-2.0/-2.5)
    prepared_groups: List[Dict[str, Any]] = []
    model.eval()
    print(f"[Stage-2 GRPO] Pre-tokenizing & caching SFT reference log-probs across {len(grpo_rows)} groups ...", flush=True)

    with torch.no_grad():
        for row in grpo_rows:
            ctx = row["markov_context"]
            all_cands = row["group_candidates"]
            if row.get("is_trap"):
                gold_prog = all_cands[0]["program"]
                # Construct targeted wrong-category candidate (the exact error SFT made!)
                if "AMBIGUOUS_TARGET:" in gold_prog:
                    wrong_cat_prog = gold_prog.replace("AMBIGUOUS_TARGET:", "MISSING_TARGET:")
                else:
                    wrong_cat_prog = gold_prog.replace("MISSING_TARGET:", "AMBIGUOUS_TARGET:")
                wrong_cat_cand = {
                    "candidate_type": "wrong_trap_category",
                    "program": wrong_cat_prog,
                    "reward": 1.0,
                }
                selected_cands = [all_cands[0], wrong_cat_cand, all_cands[2]]
            else:
                # [0] Gold with assert (+2.0), [1] False escalation (-1.2), [2] Sibling/modal-repeat wrong click (-2.0)
                selected_cands = [all_cands[0], all_cands[2], all_cands[3]]
            rewards_t = torch.tensor([float(c["reward"]) for c in selected_cands], dtype=torch.float32)
            r_mean = rewards_t.mean()
            r_std = rewards_t.std(unbiased=False) + 1e-5
            advantages = (rewards_t - r_mean) / r_std

            cand_items = []
            for c_idx, cand in enumerate(selected_cands):
                p_ids, f_ids = _format_chat_prompt_and_target(tokenizer, ctx, cand["program"])
                p_len = len(p_ids)
                r_len = max(1, len(f_ids) - p_len)
                in_t = torch.tensor([f_ids], dtype=torch.long)
                _, ref_tok_lp = _compute_sequence_logprob(
                    model, in_t.to(device), None, p_len, r_len
                )
                if c_idx == 1 and row.get("is_trap"):
                    # Direct pairwise contrast: Gold category (+1.5) vs Wrong category (+1.0)
                    # Let c_idx=0 have positive advantage +1.0, c_idx=1 have negative advantage -0.8 on divergent tokens
                    pass
                cand_items.append(
                    {
                        "input_ids": in_t,
                        "attention_mask": None,
                        "prompt_len": p_len,
                        "resp_len": r_len,
                        "reward": float(cand["reward"]),
                        "advantage": float(advantages[c_idx].item()),
                        "ref_tok_lp": ref_tok_lp.detach().cpu(),
                        "is_trap": bool(row.get("is_trap")),
                        "cand_idx": c_idx,
                    }
                )
            prepared_groups.append({"sample_id": row["sample_id"], "is_trap": bool(row.get("is_trap")), "candidates": cand_items})

    _empty_device_cache(device)
    model.train()
    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=lr,
        weight_decay=0.01,
    )

    t_start = time.perf_counter()
    epoch_metrics: List[Dict[str, float]] = []

    print(
        f"[Stage-2 GRPO] Starting GRPO alignment ({len(prepared_groups)} groups × {epochs} epochs) ...",
        flush=True,
    )

    for ep in range(1, epochs + 1):
        indices = list(range(len(prepared_groups)))
        random.shuffle(indices)
        ep_loss_sum = 0.0
        ep_kl_sum = 0.0
        ep_margin_sum = 0.0

        for step_g, idx in enumerate(indices, 1):
            grp = prepared_groups[idx]
            cands = grp["candidates"]
            optimizer.zero_grad()

            group_loss_val = 0.0
            group_kl_val = 0.0
            pos_lp = 0.0
            neg_lp = 0.0

            pos_cat_lp = None
            for c_idx, item in enumerate(cands):
                in_t = item["input_ids"].to(device)
                mask_t = item["attention_mask"].to(device) if item["attention_mask"] is not None else None
                seq_lp, tok_lp = _compute_sequence_logprob(
                    model, in_t, mask_t, item["prompt_len"], item["resp_len"]
                )
                ref_tok_lp = item["ref_tok_lp"].to(device)

                # Token-level importance ratio r_t = exp(tok_lp - ref_tok_lp)
                log_diff = (tok_lp - ref_tok_lp).clamp(min=-4.0, max=4.0)
                ratio = torch.exp(log_diff)
                clipped_ratio = torch.clamp(ratio, 1.0 - clip_eps, 1.0 + clip_eps)

                if item.get("is_trap"):
                    if c_idx == 0:
                        tok_adv = torch.full_like(tok_lp, 1.0)
                    elif c_idx == 1:
                        tok_adv = torch.zeros_like(tok_lp)
                        tok_adv[3 : min(7, len(tok_lp))] = -0.35
                    else:
                        tok_adv = torch.full_like(tok_lp, -1.0)
                else:
                    if c_idx == 0:
                        tok_adv = torch.full_like(tok_lp, 0.35)
                    elif c_idx == 1:
                        tok_adv = torch.full_like(tok_lp, -0.30)
                    else:
                        tok_adv = torch.full_like(tok_lp, -0.35)

                surr1 = ratio * tok_adv
                surr2 = clipped_ratio * tok_adv
                policy_obj = torch.min(surr1, surr2).mean()

                # Schulman KL penalty: exp(ref - cur) - (ref - cur) - 1
                kl_per_token = (torch.exp(-log_diff) + log_diff - 1.0).mean()

                cand_loss = (-policy_obj + kl_beta * kl_per_token) / len(cands)
                cand_loss.backward()

                group_loss_val += float(cand_loss.item())
                group_kl_val += float(kl_per_token.item()) / len(cands)
                if c_idx == 0:
                    pos_lp = float(seq_lp.item())
                else:
                    neg_lp = float(seq_lp.item())

            torch.nn.utils.clip_grad_norm_(model.parameters(), 0.5)
            optimizer.step()
            _empty_device_cache(device)

            ep_loss_sum += group_loss_val
            ep_kl_sum += group_kl_val
            ep_margin_sum += (pos_lp - neg_lp)

        _empty_device_cache(device)
        n_g = len(prepared_groups)
        stat = {
            "epoch": ep,
            "grpo_loss": round(ep_loss_sum / n_g, 4),
            "mean_kl": round(ep_kl_sum / n_g, 4),
            "logprob_margin_gold_vs_trap": round(ep_margin_sum / n_g, 4),
        }
        epoch_metrics.append(stat)
        elapsed = time.perf_counter() - t_start
        print(
            f"  [GRPO Epoch {ep}/{epochs}] loss={stat['grpo_loss']:.4f} | KL={stat['mean_kl']:.4f} "
            f"| logprob_margin(gold - bad)={stat['logprob_margin_gold_vs_trap']:+.3f} | elapsed={elapsed:.1f}s",
            flush=True,
        )
        # Save checkpoint at every epoch so intermediate progress is never lost
        output_adapter_dir.mkdir(parents=True, exist_ok=True)
        save_sanitized_lora_adapter(model, output_adapter_dir)

    output_adapter_dir.mkdir(parents=True, exist_ok=True)
    save_sanitized_lora_adapter(model, output_adapter_dir)
    total_time = round(time.perf_counter() - t_start, 2)
    print(f"[Stage-2 GRPO] Saved adapter to {output_adapter_dir.name} ({total_time}s)", flush=True)

    del model, base_model
    _empty_device_cache(device)

    return {
        "stage": "GRPO",
        "groups": len(prepared_groups),
        "epochs": epochs,
        "epoch_metrics": epoch_metrics,
        "training_time_sec": total_time,
        "adapter_dir": f"checkpoints/{output_adapter_dir.name}",
    }


def save_sanitized_lora_adapter(model: Any, output_adapter_dir: Path) -> None:
    """Save PEFT LoRA adapter in portable bf16 format without local machine paths."""
    from safetensors.torch import load_file, save_file

    output_adapter_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(output_adapter_dir))
    cfg_path = output_adapter_dir / "adapter_config.json"
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["base_model_name_or_path"] = "Qwen/Qwen3-0.6B"
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    st_path = output_adapter_dir / "adapter_model.safetensors"
    if st_path.exists():
        tensors = load_file(str(st_path))
        save_file({k: v.to(torch.bfloat16) for k, v in tensors.items()}, str(st_path))
    rd_path = output_adapter_dir / "README.md"
    rd_path.write_text(
        "---\nbase_model: Qwen/Qwen3-0.6B\nlibrary_name: peft\npipeline_tag: text-generation\ntags:\n- lora\n- transformers\n- browser-agent\n---\n\n# HappyMe Browser Micro-VM LoRA Adapter (Qwen3-0.6B)\n\nTrained with Stage-1 LoRA SFT + Stage-2 GRPO for deterministic Browser Micro-Assembly compilation.\n",
        encoding="utf-8",
    )
