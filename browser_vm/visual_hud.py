"""In-Browser Visual HUD & Slot Badge Overlay for Live Headed Chrome Execution.

Injects a zero-interference (`pointer-events: none`, `data-bvm-ignore="true"`) visual overlay
directly into the live browser page so the human operator can watch:
1. `#0..#N` floating badges on every interactive slot discovered by `AXTreeExtractor`.
2. Top-right `HappyMe Micro-VM HUD` panel displaying:
   - Current Goal (`[1. GOAL]`)
   - Frame counter & VM Status (`READY`, `RUNNING`, `HALTED_DONE`, `TRAPPED`)
   - Live step-by-step Micro-Assembly execution feed
3. Real-time pulse ring animation around the target element before `OP_ASSERT_*`, `OP_CLICK`, `OP_CLEAR_AND_TYPE`, etc.
4. Flashing amber/red highlight on ambiguous candidate slots when `OP_TRAP_ESCALATE` is raised.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from .types import PageSnapshot


_JS_RENDER_HUD_AND_BADGES = r"""
(payload) => {
  const { frameId, vmStatus, goal, slots, lastInstruction, trapReason } = payload;

  // 1. Ensure style sheet exists
  if (!document.getElementById('bvm-hud-style')) {
    const style = document.createElement('style');
    style.id = 'bvm-hud-style';
    style.setAttribute('data-bvm-ignore', 'true');
    style.textContent = `
      #bvm-hud-root {
        position: fixed;
        inset: 0;
        pointer-events: none;
        z-index: 2147483640;
        font-family: -apple-system, BlinkMacSystemFont, "SF Mono", Menlo, monospace;
      }
      .bvm-slot-badge {
        position: fixed;
        padding: 1px 5px;
        border-radius: 4px;
        font-size: 11px;
        font-weight: 700;
        line-height: 14px;
        color: #fff;
        background: #1d4ed8;
        border: 1px solid rgba(255,255,255,0.85);
        box-shadow: 0 2px 6px rgba(0,0,0,0.22);
        transform: translate(-4px, -10px);
        transition: all 0.15s ease;
      }
      .bvm-slot-badge.disabled {
        background: #64748b;
      }
      .bvm-slot-box {
        position: fixed;
        border: 1.5px dashed rgba(37, 99, 235, 0.45);
        border-radius: 5px;
        pointer-events: none;
        transition: all 0.15s ease;
      }
      .bvm-active-ring {
        position: fixed;
        border: 3px solid #10b981;
        background: rgba(16, 185, 129, 0.14);
        border-radius: 7px;
        box-shadow: 0 0 0 4px rgba(16, 185, 129, 0.28);
        pointer-events: none;
        transition: all 0.18s ease-out;
      }
      .bvm-active-ring.mutate {
        border-color: #f59e0b;
        background: rgba(245, 158, 11, 0.18);
        box-shadow: 0 0 0 5px rgba(245, 158, 11, 0.32);
      }
      .bvm-active-ring.trap {
        border-color: #ef4444;
        background: rgba(239, 68, 68, 0.18);
        box-shadow: 0 0 0 5px rgba(239, 68, 68, 0.35);
      }
      .bvm-action-tag {
        position: fixed;
        padding: 3px 8px;
        border-radius: 5px;
        font-size: 12px;
        font-weight: 700;
        color: #fff;
        background: #0f172a;
        box-shadow: 0 4px 12px rgba(0,0,0,0.25);
        white-space: nowrap;
      }
      #bvm-hud-panel {
        position: fixed;
        bottom: 16px;
        right: 16px;
        width: 390px;
        background: rgba(15, 23, 42, 0.92);
        backdrop-filter: blur(8px);
        color: #f8fafc;
        border-radius: 10px;
        padding: 12px 14px;
        box-shadow: 0 10px 28px rgba(0,0,0,0.35);
        border: 1px solid rgba(148, 163, 184, 0.25);
        font-size: 12px;
      }
      .bvm-hud-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        border-bottom: 1px solid rgba(148, 163, 184, 0.2);
        padding-bottom: 6px;
        margin-bottom: 8px;
      }
      .bvm-status-pill {
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 11px;
        font-weight: 700;
      }
      .bvm-status-READY, .bvm-status-RUNNING { background: #2563eb; color: #fff; }
      .bvm-status-HALTED_DONE { background: #10b981; color: #fff; }
      .bvm-status-TRAPPED { background: #ef4444; color: #fff; }
    `;
    document.head.appendChild(style);
  }

  let root = document.getElementById('bvm-hud-root');
  if (!root) {
    root = document.createElement('div');
    root.id = 'bvm-hud-root';
    root.setAttribute('data-bvm-ignore', 'true');
    document.body.appendChild(root);
  }
  root.innerHTML = '';

  // 2. Render slot badges & dashed bounding boxes
  for (const s of slots) {
    if (!s.bbox) continue;
    const box = document.createElement('div');
    box.className = 'bvm-slot-box';
    box.style.left = `${s.bbox.x}px`;
    box.style.top = `${s.bbox.y}px`;
    box.style.width = `${s.bbox.w}px`;
    box.style.height = `${s.bbox.h}px`;
    root.appendChild(box);

    const badge = document.createElement('div');
    badge.className = 'bvm-slot-badge' + (s.disabled ? ' disabled' : '');
    badge.style.left = `${s.bbox.x}px`;
    badge.style.top = `${Math.max(12, s.bbox.y)}px`;
    badge.textContent = `#${s.slot_id}`;
    root.appendChild(badge);
  }

  // 3. Render bottom-right HUD status panel
  const panel = document.createElement('div');
  panel.id = 'bvm-hud-panel';
  const instHtml = lastInstruction
    ? `<div style="margin-top:6px;padding:6px 8px;background:rgba(30,41,59,0.9);border-radius:6px;color:#38bdf8;font-weight:600;word-break:break-all;">▶ ${lastInstruction}</div>`
    : '';
  const trapHtml = trapReason
    ? `<div style="margin-top:6px;padding:6px 8px;background:rgba(127,29,29,0.85);border:1px solid #f87171;border-radius:6px;color:#fecaca;font-weight:600;">🚨 ${trapReason}</div>`
    : '';

  panel.innerHTML = `
    <div class="bvm-hud-header">
      <span style="font-weight:700;color:#93c5fd;">⚡ HappyMe Browser Micro-VM (F${frameId})</span>
      <span class="bvm-status-pill bvm-status-${vmStatus}">${vmStatus}</span>
    </div>
    <div style="color:#cbd5e1;line-height:1.4;">
      <strong style="color:#94a3b8;">GOAL:</strong> ${goal || '(idle)'}
    </div>
    ${instHtml}
    ${trapHtml}
  `;
  root.appendChild(panel);
}
"""

_JS_HIGHLIGHT_SLOT_STEP = r"""
(payload) => {
  const { bbox, label, kind } = payload;
  const root = document.getElementById('bvm-hud-root');
  if (!root || !bbox) return;

  // Remove previous active rings
  root.querySelectorAll('.bvm-active-ring, .bvm-action-tag').forEach(el => el.remove());

  const ring = document.createElement('div');
  ring.className = `bvm-active-ring ${kind || ''}`;
  ring.style.left = `${bbox.x - 4}px`;
  ring.style.top = `${bbox.y - 4}px`;
  ring.style.width = `${bbox.w + 8}px`;
  ring.style.height = `${bbox.h + 8}px`;
  root.appendChild(ring);

  const tag = document.createElement('div');
  tag.className = 'bvm-action-tag';
  tag.style.left = `${bbox.x}px`;
  tag.style.top = `${Math.max(4, bbox.y - 28)}px`;
  tag.textContent = label;
  root.appendChild(tag);
}
"""


class BrowserVisualHUD:
    """Renders real-time slot badges, active instruction highlights, and HUD status inside Headed Chrome."""

    def __init__(self, step_delay_ms: int = 450) -> None:
        self.step_delay_ms = step_delay_ms

    def render_snapshot(
        self,
        page: Any,
        snapshot: PageSnapshot,
        vm_status: str,
        goal: str,
        last_instruction: str = "",
        trap_reason: str = "",
    ) -> None:
        slots_data = [
            {
                "slot_id": s.slot_id,
                "role": s.role,
                "name": s.name,
                "disabled": s.is_disabled(),
                "bbox": (
                    {"x": s.bbox.x, "y": s.bbox.y, "w": s.bbox.w, "h": s.bbox.h}
                    if s.bbox
                    else None
                ),
            }
            for s in snapshot.slots
        ]
        try:
            page.evaluate(
                _JS_RENDER_HUD_AND_BADGES,
                {
                    "frameId": snapshot.frame_id,
                    "vmStatus": vm_status,
                    "goal": goal,
                    "slots": slots_data,
                    "lastInstruction": last_instruction,
                    "trapReason": trap_reason,
                },
            )
        except Exception:
            pass

    def highlight_slot_action(
        self,
        page: Any,
        snapshot: PageSnapshot,
        slot_id: Optional[int],
        instruction_line: str,
        vm_status: str,
        goal: str,
        kind: str = "mutate",
        trap_reason: str = "",
    ) -> None:
        self.render_snapshot(
            page=page,
            snapshot=snapshot,
            vm_status=vm_status,
            goal=goal,
            last_instruction=instruction_line,
            trap_reason=trap_reason,
        )
        if slot_id is not None:
            slot = snapshot.get_slot(slot_id)
            if slot and slot.bbox:
                try:
                    page.evaluate(
                        _JS_HIGHLIGHT_SLOT_STEP,
                        {
                            "bbox": {
                                "x": slot.bbox.x,
                                "y": slot.bbox.y,
                                "w": slot.bbox.w,
                                "h": slot.bbox.h,
                            },
                            "label": instruction_line,
                            "kind": kind,
                        },
                    )
                except Exception:
                    pass
        if self.step_delay_ms > 0:
            try:
                page.wait_for_timeout(self.step_delay_ms)
            except Exception:
                pass
