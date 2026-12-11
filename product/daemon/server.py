#!/usr/bin/env python3
"""HappyMe Local Browser Micro-VM Compiler Daemon (`http://127.0.0.1:17380`).

Powers the HappyMe Chrome Extension (Manifest V3) so the Qwen3-0.6B + Stage-2 GRPO
Micro-VM Agent sits directly inside the user's everyday Chrome browser.

Endpoints:
  - GET  /api/health       : Daemon status, model info, active device, and latency stats
  - GET  /api/extractor_js : Returns the canonical `_JS_EXTRACT_SLOTS` script from `browser_vm.ax_extractor`
  - POST /api/observe      : Normalizes raw DOM snapshot & returns slots, ambiguity/disabled hints, and DOM diff
  - POST /api/compile_step : Runs one Markov frame (GoalSpec -> 4-segment context -> Qwen3-0.6B compile -> ISA parse)
  - POST /api/evaluate_halt: Evaluates `HaltSpec` on the post-action snapshot to decide HALTED_DONE vs DEFERRED_HALT
  - POST /api/reset        : Clears the session state for a tab
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from browser_vm.ax_extractor import _JS_EXTRACT_SLOTS, normalize_ax_snapshot
from browser_vm.dom_diff import compute_dom_diff
from browser_vm.goal_spec import GoalSpec
from browser_vm.inference_eval import TinyCompilerEngine
from browser_vm.isa import MicroInstruction, format_instruction, parse_program
from browser_vm.types import (
    DomDiffResult,
    LedgerEntry,
    PageSnapshot,
    SlotNode,
    TrapSignal,
    TrapType,
    VMStatus,
)
from browser_vm.vm import MAX_AMBIGUITY_HINTS, REGISTER_REF_RE


@dataclass
class TabVMSession:
    """Per-tab Markov state maintained by the local daemon."""

    tab_id: str
    goal: str = ""
    frame_id: int = 0
    step_idx: int = 0
    status: VMStatus = VMStatus.READY
    prev_snapshot: Optional[PageSnapshot] = None
    curr_snapshot: Optional[PageSnapshot] = None
    last_diff: Optional[DomDiffResult] = None
    ledger: List[LedgerEntry] = field(default_factory=list)
    registers: Dict[str, str] = field(default_factory=dict)
    initial_url: str = ""
    spec: Optional[GoalSpec] = None
    last_program: str = ""

    def reset(self, goal: str = "", clear_ledger: bool = True) -> None:
        self.goal = goal
        self.status = VMStatus.READY
        if clear_ledger:
            self.ledger.clear()
            self.registers.clear()
            self.step_idx = 0
            self.prev_snapshot = None
            self.last_program = ""
        if goal:
            self.spec = GoalSpec.compile(goal, max_frames=8)
            self.spec.bind(self.registers)

    def ingest_snapshot(self, raw_snapshot: Dict[str, Any]) -> PageSnapshot:
        self.frame_id += 1
        self.prev_snapshot = self.curr_snapshot
        self.curr_snapshot = normalize_ax_snapshot(raw_snapshot, frame_id=self.frame_id)
        self.last_diff = compute_dom_diff(self.prev_snapshot, self.curr_snapshot)
        if not self.initial_url and self.curr_snapshot.url:
            self.initial_url = self.curr_snapshot.url
        return self.curr_snapshot

    def append_client_ledger(self, entries: List[Dict[str, Any]]) -> None:
        for item in entries:
            if item.get("replace_last_trap") and self.ledger:
                self.ledger.pop()
                self.step_idx = max(0, self.step_idx - 1)
            self.step_idx += 1
            self.ledger.append(
                LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=int(item.get("frame_id") or self.frame_id or 1),
                    opcode=str(item.get("opcode", "")),
                    semantic_target=str(item.get("semantic_target", "")),
                    arg_summary=str(item.get("arg_summary", "")),
                    outcome=str(item.get("outcome", "OK")),
                )
            )

    def compile_markov_context(self) -> str:
        assert self.curr_snapshot is not None
        snap = self.curr_snapshot
        diff = self.last_diff or compute_dom_diff(None, snap)

        seg_goal = f"[1. GOAL]\n{self.goal}"

        ledger_lines: List[str] = []
        if not self.ledger:
            ledger_lines.append("Status: READY | Step: 0 | LastTrap: NONE")
            ledger_lines.append("(No instructions executed yet)")
        else:
            ledger_lines.append(
                f"Status: {self.status.value} | Step: {self.step_idx} | LastTrap: NONE"
            )
            for entry in self.ledger[-8:]:
                ledger_lines.append(entry.to_ledger_line())
        if self.registers:
            reg_str = ", ".join(f"${k}={json.dumps(v, ensure_ascii=False)}" for k, v in self.registers.items())
            ledger_lines.append(f"Registers: {{{reg_str}}}")
        else:
            ledger_lines.append("Registers: {}")
        seg_ledger = "[2. VM_LEDGER]\n" + "\n".join(ledger_lines)

        seg_diff = f"[3. DOM_DIFF_HINT]\n{diff.to_hint_block()}"

        added_ids = diff.added_slot_ids
        mod_ids = diff.modified_slot_ids
        view_header = (
            f"Frame: F{snap.frame_id} | URL: {snap.url} | Title: \"{snap.title}\" | "
            f"ScrollY: {snap.scroll_y}/{snap.max_scroll_y} | Valid Slots: #0..#{max(0, len(snap.slots) - 1)}"
        )
        if snap.active_Modal_or_dialog:
            view_header += f' | ActiveModal: "{snap.active_Modal_or_dialog}"'

        slot_lines: List[str] = [view_header]
        if snap.alerts_or_toasts:
            for t in snap.alerts_or_toasts:
                slot_lines.append(f'  [ALERT/TOAST] "{t}"')
        for dup in snap.get_Duplicate_button_summary()[:MAX_AMBIGUITY_HINTS]:
            slot_lines.append(f"  [{dup}]")
        for dis in snap.get_disabled_summary():
            slot_lines.append(f"  [{dis}]")

        for slot in snap.slots:
            if slot.slot_id in added_ids:
                marker = "[+NEW]"
            elif slot.slot_id in mod_ids:
                marker = "[~MOD]"
            else:
                marker = "      "
            slot_lines.append(slot.to_view_line(marker=marker))

        seg_view = "[4. CURRENT_VIEW]\n" + "\n".join(slot_lines)
        return f"{seg_goal}\n\n{seg_ledger}\n\n{seg_diff}\n\n{seg_view}"

    def expand_instruction_registers(
        self, instructions: List[MicroInstruction]
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        out: List[Dict[str, Any]] = []
        for inst in instructions:
            arg_str = inst.arg_str
            if arg_str and "$" in arg_str:
                missing: List[str] = []

                def _sub(match: "re.Match[str]") -> str:
                    name = match.group(1)
                    if name not in self.registers:
                        missing.append(name)
                        return match.group(0)
                    return str(self.registers[name])

                resolved = REGISTER_REF_RE.sub(_sub, arg_str)
                if missing:
                    return [], {
                        "trap_type": TrapType.UNDEFINED_REGISTER.value,
                        "reason": f"Unbound register(s) {sorted(set(missing))} in operand \"{arg_str}\"",
                        "failed_instruction": format_instruction(inst),
                    }
                inst = replace(inst, arg_str=resolved)

            out.append(
                {
                    "opcode": inst.opcode,
                    "slot_id": inst.slot_id,
                    "arg_str": inst.arg_str,
                    "arg_int": inst.arg_int,
                    "reg_name": getattr(inst, "reg_name", None),
                    "commit": inst.commit,
                    "raw_line": format_instruction(inst),
                }
            )
        return out, None


class DaemonState:
    def __init__(self, engine: TinyCompilerEngine, root_dir: Path) -> None:
        self.engine = engine
        self.root_dir = root_dir
        self.lock = threading.Lock()
        self.sessions: Dict[str, TabVMSession] = {}
        self.started_at = time.time()
        self.total_compiles = 0

    def get_session(self, tab_id: str) -> TabVMSession:
        if tab_id not in self.sessions:
            self.sessions[tab_id] = TabVMSession(tab_id=tab_id)
        return self.sessions[tab_id]


def serialize_snapshot_summary(snap: PageSnapshot, diff: Optional[DomDiffResult]) -> Dict[str, Any]:
    added_ids = diff.added_slot_ids if diff else set()
    mod_ids = diff.modified_slot_ids if diff else set()
    return {
        "frame_id": snap.frame_id,
        "url": snap.url,
        "title": snap.title,
        "scroll_y": snap.scroll_y,
        "max_scroll_y": snap.max_scroll_y,
        "active_modal": snap.active_Modal_or_dialog,
        "alerts": snap.alerts_or_toasts,
        "ambiguity_hints": snap.get_Duplicate_button_summary()[:MAX_AMBIGUITY_HINTS],
        "disabled_hints": snap.get_disabled_summary(),
        "dom_diff_hint": diff.to_hint_block() if diff else "- INITIAL_FRAME (no prior frame diff)",
        "slots": [
            {
                "slot_id": s.slot_id,
                "role": s.role,
                "name": s.name,
                "value": s.value,
                "placeholder": s.placeholder,
                "states": s.states,
                "context_path": s.context_path,
                "editable": s.editable,
                "submits_on_enter": s.submits_on_enter,
                "form_owner": s.form_owner,
                "bbox": asdict(s.bbox) if s.bbox else None,
                "marker": "+NEW" if s.slot_id in added_ids else ("~MOD" if s.slot_id in mod_ids else ""),
                "view_line": s.to_view_line().strip(),
            }
            for s in snap.slots
        ],
    }


def make_handler(daemon: DaemonState):
    class HappyMeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[happyme-daemon] {self.address_string()} - {fmt % args}", flush=True)

        def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]

            if path_only in ("/", "/index.html"):
                ext_dir = daemon.root_dir / "product" / "chrome-extension"
                html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>HappyMe — In-Browser Micro-VM Launchpad</title>
  <style>
    :root {{ --bg:#090d16; --card:#111827; --border:#1f2937; --accent:#38bdf8; --green:#22c55e; --text:#f8fafc; --muted:#94a3b8; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; padding:32px 20px; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; line-height:1.6; }}
    .wrap {{ max-width:920px; margin:0 auto; }}
    .hero {{ background:linear-gradient(135deg,#0f172a 0%,#1e1b4b 100%); border:1px solid rgba(56,189,248,0.35); border-radius:16px; padding:24px 28px; margin-bottom:22px; display:flex; align-items:center; justify-content:space-between; gap:20px; }}
    h1 {{ margin:0 0 6px 0; font-size:22px; display:flex; align-items:center; gap:10px; }}
    .badge {{ background:rgba(34,197,94,0.15); color:var(--green); border:1px solid rgba(34,197,94,0.4); padding:3px 10px; border-radius:999px; font-size:12px; font-weight:700; }}
    .grid {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; margin-bottom:22px; }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:20px; }}
    h2 {{ margin:0 0 10px 0; font-size:16px; color:var(--accent); }}
    code {{ background:#070a12; color:#e2e8f0; padding:2px 6px; border-radius:5px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
    .btn {{ display:inline-flex; align-items:center; gap:6px; background:#0284c7; color:#fff; text-decoration:none; padding:8px 14px; border-radius:8px; font-size:13px; font-weight:600; border:none; cursor:pointer; }}
    .btn:hover {{ background:#0369a1; }}
    .btn.secondary {{ background:#1e293b; border:1px solid #334155; color:#e2e8f0; }}
    .target-list {{ display:flex; flex-direction:column; gap:10px; margin-top:12px; }}
    .target-item {{ background:#0b0f19; border:1px solid #1e293b; border-radius:10px; padding:12px 14px; display:flex; align-items:center; justify-content:space-between; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hero">
      <div>
        <h1>⚡ HappyMe Browser Micro-VM <span class="badge">● Daemon Online ({daemon.engine.device.upper()})</span></h1>
        <div style="color:var(--muted);font-size:14px;">Qwen3-0.6B + Stage-2 GRPO LoRA (WiSE-FT α=0.45) — 驻留在你自己的 Chrome 浏览器中实时感知并执行指令。</div>
      </div>
      <a class="btn" href="javascript:(function(){{var s=document.createElement('script');s.src='http://127.0.0.1:17380/embed.js?t='+Date.now();document.documentElement.appendChild(s);}})();" title="拖拽我到 Chrome 书签栏">📌 拖拽到书签栏：⚡ HappyMe VM</a>
    </div>

    <div class="grid">
      <div class="card">
        <h2>🚀 立即在当前浏览器零配置体验（已内置 VM 浮层）</h2>
        <div style="color:var(--muted);font-size:13px;">点击下方任一页面打开后，按 <b>Option+K (Alt+K)</b> 或点击页面右下角 <b>⚡ HappyMe VM</b> 胶囊即可直接输入指令执行：</div>
        <div class="target-list">
          <div class="target-item">
            <div>
              <div style="font-weight:700;">1. GitHub Issues 靶场 (多条件过滤 + 弹窗闭环)</div>
              <div style="color:var(--muted);font-size:12px;">试试输入：<code>关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue</code></div>
            </div>
            <a class="btn" href="/targets/real_github_issues.html">打开体验 →</a>
          </div>
          <div class="target-item">
            <div>
              <div style="font-weight:700;">2. 企业订单管理后台 (表格行级作用域 + 确认弹窗)</div>
              <div style="color:var(--muted);font-size:12px;">试试输入：<code>取消【MacBook Pro 16寸 (ORD-101)】订单，在确认弹窗填写取消原因「客户要求改配 64G 内存」并确认取消</code></div>
            </div>
            <a class="btn" href="/targets/mock_enterprise_app.html">打开体验 →</a>
          </div>
          <div class="target-item">
            <div>
              <div style="font-weight:700;">3. 云 IAM 权限控制台 (表单联动与安全陷阱拦截)</div>
              <div style="color:var(--muted);font-size:12px;">试试输入：<code>将环境切换为「Production (生产环境)」</code></div>
            </div>
            <a class="btn" href="/targets/mock_cloud_iam.html">打开体验 →</a>
          </div>
        </div>
      </div>

      <div class="card">
        <h2>🌐 在任意公网网站（B站 / GitHub / HN / Apple）常驻使用</h2>
        <div style="color:var(--muted);font-size:13px;margin-bottom:10px;">将 Chrome 扩展安装到你当前的浏览器后，所有公网标签页均自动激活 <b>Option+K</b> 命令栏与右侧 <b>Side Panel 驾驶舱</b>：</div>
        <ol style="margin:0;padding-left:18px;font-size:13px;color:#cbd5e1;">
          <li style="margin-bottom:8px;">复制扩展目录路径：<br/>
            <code id="ext-path" style="display:inline-block;margin-top:4px;padding:4px 8px;">{ext_dir}</code>
            <button class="btn secondary" style="padding:3px 8px;font-size:11px;margin-left:6px;" onclick="navigator.clipboard.writeText('{ext_dir}');this.textContent='✅ 已复制';">复制路径</button>
          </li>
          <li style="margin-bottom:8px;">在地址栏打开 <code>chrome://extensions/</code>，开启右上角<b>「开发者模式」</b>。</li>
          <li style="margin-bottom:8px;">点击左上角<b>「加载已解压的扩展程序」</b>，粘贴上面的路径即可！</li>
        </ol>
        <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);font-size:12px;color:var(--muted);">
          💡 <b>当前页也已挂载 HappyMe VM</b>：你现在就可以直接按 <b>Option+K</b> 或点击右下角 <b>⚡ HappyMe VM</b> 胶囊试一试（例如输入：<code>打开 GitHub Issues 靶场</code>）！
        </div>
      </div>
    </div>
  </div>
  <script src="/embed.js"></script>
</body>
</html>"""
                self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path_only == "/embed.js":
                js_path = daemon.root_dir / "product" / "chrome-extension" / "content_vm.js"
                self._send_bytes(js_path.read_bytes(), "application/javascript; charset=utf-8")
                return

            if path_only.startswith("/targets/"):
                rel_name = path_only[len("/targets/"):]
                target_file = (daemon.root_dir / "targets" / rel_name).resolve()
                if target_file.exists() and target_file.is_file():
                    raw_html = target_file.read_text(encoding="utf-8")
                    if "/embed.js" not in raw_html:
                        raw_html = raw_html.replace("</body>", '<script src="/embed.js"></script></body>')
                    self._send_bytes(raw_html.encode("utf-8"), "text/html; charset=utf-8")
                    return

            if self.path.startswith("/api/health"):
                self._send_json(
                    {
                        "ok": True,
                        "service": "happyme-browser-vm-daemon",
                        "model": "Qwen3-0.6B + Stage-2 GRPO LoRA (WiSE-FT α=0.45)",
                        "device": daemon.engine.device,
                        "uptime_s": round(time.time() - daemon.started_at, 1),
                        "total_compiles": daemon.total_compiles,
                        "active_tabs": len(daemon.sessions),
                    }
                )
                return

            if self.path.startswith("/api/extractor_js"):
                self._send_json({"ok": True, "extractor_js": _JS_EXTRACT_SLOTS})
                return

            self._send_json({"ok": False, "error": f"Unknown path: {self.path}"}, status=404)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            try:
                data = json.loads(raw_body) if raw_body else {}
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, status=400)
                return

            tab_id = str(data.get("tab_id", "default"))

            if self.path.startswith("/api/reset"):
                with daemon.lock:
                    sess = daemon.get_session(tab_id)
                    sess.reset(goal=str(data.get("goal", "")), clear_ledger=True)
                self._send_json({"ok": True, "tab_id": tab_id})
                return

            if self.path.startswith("/api/observe"):
                raw_snap = data.get("raw_snapshot") or {}
                with daemon.lock:
                    sess = daemon.get_session(tab_id)
                    snap = sess.ingest_snapshot(raw_snap)
                    summary = serialize_snapshot_summary(snap, sess.last_diff)
                    summary["ledger"] = [e.to_ledger_line() for e in sess.ledger]
                    summary["registers"] = dict(sess.registers)
                self._send_json({"ok": True, "snapshot": summary})
                return

            if self.path.startswith("/api/evaluate_halt"):
                raw_snap = data.get("raw_snapshot") or {}
                frame_step = int(data.get("frame_step", 1))
                ledger_append = data.get("ledger_append") or []
                with daemon.lock:
                    sess = daemon.get_session(tab_id)
                    if ledger_append:
                        sess.append_client_ledger(ledger_append)
                    snap = sess.ingest_snapshot(raw_snap)
                    spec = sess.spec or GoalSpec.compile(sess.goal or "goal", max_frames=8)
                    verdict = spec.halt.evaluate(
                        frame_step=frame_step,
                        diff=sess.last_diff,
                        snapshot=snap,
                        initial_url=sess.initial_url,
                    )
                    if not verdict.accepted:
                        sess.status = VMStatus.READY
                        if sess.ledger and sess.ledger[-1].opcode == "OP_HALT_DONE":
                            sess.ledger[-1].outcome = f"DEFERRED_HALT ({verdict.reason})"
                    else:
                        sess.status = VMStatus.HALTED_DONE
                    summary = serialize_snapshot_summary(snap, sess.last_diff)
                    summary["ledger"] = [e.to_ledger_line() for e in sess.ledger]
                self._send_json(
                    {
                        "ok": True,
                        "accepted": verdict.accepted,
                        "reason": verdict.reason,
                        "status": sess.status.value,
                        "snapshot": summary,
                    }
                )
                return

            if self.path.startswith("/api/compile_step"):
                goal = str(data.get("goal", "")).strip()
                raw_snap = data.get("raw_snapshot") or {}
                reset_session = bool(data.get("reset_session", False))
                ledger_append = data.get("ledger_append") or []

                with daemon.lock:
                    sess = daemon.get_session(tab_id)
                    if reset_session or (goal and goal != sess.goal):
                        sess.reset(goal=goal, clear_ledger=True)
                    elif ledger_append:
                        sess.append_client_ledger(ledger_append)

                    snap = sess.ingest_snapshot(raw_snap)
                    if reset_session:
                        sess.initial_url = snap.url

                    markov_ctx = sess.compile_markov_context()
                    max_slot = max(0, len(snap.slots) - 1)
                    gen = daemon.engine.compile(
                        markov_context=markov_ctx,
                        max_slot_id=max_slot,
                        mode="grpo_zero_shot",
                        constrain_slots=True,
                        max_new_tokens=192,
                    )
                    daemon.total_compiles += 1
                    program_text = gen.text
                    sess.last_program = program_text

                    instructions, parse_trap = parse_program(program_text)
                    expanded_insts: List[Dict[str, Any]] = []
                    trap_dict: Optional[Dict[str, Any]] = None

                    if parse_trap is not None:
                        trap_dict = {
                            "trap_type": parse_trap.trap_type.value,
                            "reason": parse_trap.reason,
                            "failed_instruction": parse_trap.failed_instruction,
                        }
                    else:
                        expanded_insts, reg_trap = sess.expand_instruction_registers(instructions)
                        if reg_trap is not None:
                            trap_dict = reg_trap

                    summary = serialize_snapshot_summary(snap, sess.last_diff)

                self._send_json(
                    {
                        "ok": True,
                        "tab_id": tab_id,
                        "goal": sess.goal,
                        "frame_id": snap.frame_id,
                        "program_text": program_text,
                        "latency_ms": round(gen.latency_ms, 1),
                        "new_tokens": gen.new_tokens,
                        "truncated": gen.hit_token_limit,
                        "instructions": expanded_insts,
                        "parse_trap": trap_dict,
                        "markov_context": markov_ctx,
                        "registers": dict(sess.registers),
                        "ledger": [e.to_ledger_line() for e in sess.ledger],
                        "snapshot": summary,
                    }
                )
                return

            self._send_json({"ok": False, "error": f"Unknown endpoint: {self.path}"}, status=404)

    return HappyMeHandler


def main() -> None:
    root = Path(__file__).resolve().parent.parent.parent
    ap = argparse.ArgumentParser(description="HappyMe Local Browser Micro-VM Compiler Daemon")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=17380)
    ap.add_argument(
        "--model-path",
        default=str(root / "models" / "Qwen--Qwen3-0.6B"),
    )
    ap.add_argument(
        "--adapter-path",
        default=str(root / "checkpoints" / "qwen3-0.6b-grpo-lora"),
    )
    args = ap.parse_args()

    print(
        f"======================================================================\n"
        f" 🧠 HappyMe Local Compiler Daemon starting on http://{args.host}:{args.port}\n"
        f"    Model  : {args.model_path}\n"
        f"    Adapter: {args.adapter_path}\n"
        f"======================================================================",
        flush=True,
    )
    engine = TinyCompilerEngine(model_path=args.model_path, adapter_path=args.adapter_path)
    daemon = DaemonState(engine=engine, root_dir=root)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(daemon))
    print(
        f"✅ Daemon ready on http://{args.host}:{args.port} (Device: {engine.device}) — waiting for Chrome Extension...",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down HappyMe Daemon.")
        server.server_close()


if __name__ == "__main__":
    main()
