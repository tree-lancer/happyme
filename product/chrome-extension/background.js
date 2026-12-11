/**
 * HappyMe Background Service Worker (Manifest V3)
 * -----------------------------------------------
 * Orchestrates multi-frame Markov execution across page navigations,
 * bridges the local Qwen3-0.6B Compiler Daemon (`http://127.0.0.1:17380`),
 * and synchronizes state between the In-Page Spotlight Bar and Chrome Side Panel.
 */

const DAEMON_BASE = 'http://127.0.0.1:17380';

chrome.runtime.onInstalled.addListener(() => {
  if (chrome.sidePanel && chrome.sidePanel.setPanelBehavior) {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
  }
});

chrome.commands.onCommand.addListener(async (command) => {
  if (command === 'toggle-command-bar') {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab?.id) {
      await ensureContentScript(tab.id);
      chrome.tabs.sendMessage(tab.id, { type: 'HAPPYME_TOGGLE_SPOTLIGHT' }).catch(() => {});
    }
  }
});

async function ensureContentScript(tabId) {
  try {
    const pong = await chrome.tabs.sendMessage(tabId, { type: 'HAPPYME_EXTRACT_SNAPSHOT' });
    if (pong && pong.ok) return pong.raw_snapshot;
  } catch (_) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: ['content_vm.js']
      });
      await new Promise(r => setTimeout(r, 120));
      const pong2 = await chrome.tabs.sendMessage(tabId, { type: 'HAPPYME_EXTRACT_SNAPSHOT' });
      if (pong2 && pong2.ok) return pong2.raw_snapshot;
    } catch (err) {
      throw new Error(`Cannot attach to this tab (chrome:// or restricted page): ${err.message || err}`);
    }
  }
  throw new Error('Failed to extract page snapshot from tab.');
}

async function waitForTabReady(tabId, timeoutMs = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const tab = await chrome.tabs.get(tabId);
      if (tab.status === 'complete') {
        await new Promise(r => setTimeout(r, 450));
        return;
      }
    } catch (_) {
      return;
    }
    await new Promise(r => setTimeout(r, 200));
  }
}

async function daemonFetch(path, method = 'GET', body = null) {
  const opts = {
    method,
    headers: { 'Content-Type': 'application/json' }
  };
  if (body !== null) {
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(`${DAEMON_BASE}${path}`, opts);
  return await resp.json();
}

function broadcastEvent(payload) {
  chrome.runtime.sendMessage(payload).catch(() => {});
}

function notifyTabSpotlight(tabId, running, html) {
  chrome.tabs.sendMessage(tabId, {
    type: 'HAPPYME_SPOTLIGHT_PROGRESS',
    running,
    html
  }).catch(() => {});
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

const RETRYABLE_TRAPS = new Set([
  'TRAP_ASSERTION_FAILED',
  'TRAP_SLOT_OUT_OF_BOUNDS',
  'TRAP_ILLEGAL_INSTRUCTION',
  'TRAP_ELEMENT_NOT_EDITABLE'
]);

async function runGoalLoopOnTab(tabId, goal, maxFrames = 5) {
  const traceFrames = [];
  let pendingClientLedger = [];
  let lastFailedProgram = '';

  broadcastEvent({
    type: 'HAPPYME_UI_EVENT',
    phase: 'start',
    tabId,
    goal
  });

  try {
    for (let frameStep = 1; frameStep <= maxFrames; frameStep++) {
      await waitForTabReady(tabId, 5000);
      const rawSnap = await ensureContentScript(tabId);

      notifyTabSpotlight(
        tabId,
        true,
        `<div style="color:#38bdf8;">⚡ <b>[Frame ${frameStep}]</b> Compiling across <b>${rawSnap.slots.length}</b> slots with Qwen3-0.6B...</div>`
      );

      const compiled = await daemonFetch('/api/compile_step', 'POST', {
        tab_id: String(tabId),
        goal,
        frame_step: frameStep,
        reset_session: frameStep === 1,
        raw_snapshot: rawSnap,
        ledger_append: pendingClientLedger
      });
      pendingClientLedger = [];

      if (!compiled.ok) {
        throw new Error(compiled.error || 'Daemon compile_step failed');
      }

      const programText = compiled.program_text || '';
      const latMs = compiled.latency_ms || 0;

      broadcastEvent({
        type: 'HAPPYME_UI_EVENT',
        phase: 'compiled',
        tabId,
        goal,
        frameStep,
        compiled
      });

      if (compiled.parse_trap) {
        const pt = compiled.parse_trap;
        const trapLine = `[Frame ${frameStep}] ${pt.trap_type}: ${pt.reason}`;
        notifyTabSpotlight(
          tabId,
          false,
          `<div style="color:#f43f5e;">🚨 <b>${escapeHtml(pt.trap_type)}</b>: ${escapeHtml(pt.reason)}</div>`
        );
        broadcastEvent({
          type: 'HAPPYME_UI_EVENT',
          phase: 'trapped',
          tabId,
          goal,
          frameStep,
          trap: pt,
          programText
        });
        return { ok: false, status: 'TRAPPED', trap: pt, frames: traceFrames };
      }

      notifyTabSpotlight(
        tabId,
        true,
        `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
        `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
        `<div style="color:#38bdf8;">▶️ Executing in browser DOM...</div>`
      );

      // Execute instruction burst inside the tab's content script.
      // Note: if an instruction triggers a full-page navigation, sendMessage may reject when the old document unloads.
      let execResp = null;
      const preUrl = rawSnap.url;
      try {
        execResp = await chrome.tabs.sendMessage(tabId, {
          type: 'HAPPYME_EXECUTE_BURST',
          instructions: compiled.instructions || []
        });
      } catch (_navErr) {
        // Document navigated mid-burst! Reconstruct ledger entries for the executed instructions up to navigation.
        await waitForTabReady(tabId, 7000);
        const postNavSnap = await ensureContentScript(tabId);
        const synthLedger = (compiled.instructions || []).map(inst => ({
          frame_id: compiled.frame_id,
          opcode: inst.opcode,
          semantic_target: inst.slot_id !== null ? `#${inst.slot_id}` : '',
          arg_summary: inst.arg_str || '',
          outcome: inst.opcode === 'OP_HALT_DONE' ? 'HALTED_DONE' : 'OK (navigated)'
        }));
        execResp = {
          ok: true,
          result: {
            status: 'HALTED_DONE',
            trap: null,
            repair: null,
            ledger_entries: synthLedger
          },
          post_snapshot: postNavSnap
        };
      }

      if (!execResp || !execResp.ok) {
        throw new Error(execResp?.error || 'Content script execution failed');
      }

      const execResult = execResp.result;
      pendingClientLedger = (execResult.ledger_entries || []).map(e => ({
        ...e,
        frame_id: compiled.frame_id
      }));

      // Wait briefly in case click/Enter initiated an asynchronous navigation
      await new Promise(r => setTimeout(r, 350));
      await waitForTabReady(tabId, 5000);
      let postSnap = execResp.post_snapshot;
      try {
        postSnap = await ensureContentScript(tabId);
      } catch (_) {}

      const ledgerHtml = (execResult.ledger_entries || [])
        .map(e => `<div>🛠️ ${escapeHtml(e.opcode)} ${escapeHtml(e.semantic_target)} => <b>${escapeHtml(e.outcome)}</b></div>`)
        .join('');

      traceFrames.push({
        frameStep,
        programText,
        latencyMs: latMs,
        status: execResult.status,
        repair: execResult.repair,
        trap: execResult.trap,
        ledgerEntries: execResult.ledger_entries
      });

      if (execResult.status === 'HALTED_DONE') {
        const haltEval = await daemonFetch('/api/evaluate_halt', 'POST', {
          tab_id: String(tabId),
          frame_step: frameStep,
          raw_snapshot: postSnap,
          ledger_append: pendingClientLedger
        });
        pendingClientLedger = [];

        if (haltEval.ok && !haltEval.accepted && frameStep < maxFrames) {
          notifyTabSpotlight(
            tabId,
            true,
            `<div style="color:#f59e0b;">⏳ <b>[Halt Deferred]</b> ${escapeHtml(haltEval.reason)} -> continuing to Frame ${frameStep + 1}...</div>`
          );
          broadcastEvent({
            type: 'HAPPYME_UI_EVENT',
            phase: 'deferred_halt',
            tabId,
            frameStep,
            reason: haltEval.reason,
            snapshot: haltEval.snapshot
          });
          continue;
        }

        notifyTabSpotlight(
          tabId,
          false,
          `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
          `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
          ledgerHtml +
          `<div style="color:#22c55e;margin-top:6px;font-weight:700;">✅ [HALTED_DONE] Goal completed in ${frameStep} frame(s)!</div>`
        );
        broadcastEvent({
          type: 'HAPPYME_UI_EVENT',
          phase: 'done',
          tabId,
          goal,
          frameStep,
          frames: traceFrames,
          snapshot: haltEval.snapshot
        });
        return { ok: true, status: 'HALTED_DONE', frames: traceFrames };
      }

      if (execResult.status === 'TRAPPED' && execResult.trap) {
        const trap = execResult.trap;
        const sideEffects = (execResult.ledger_entries || []).filter(
          e => e.outcome.startsWith('OK') && ['OP_CLICK', 'OP_CLEAR_AND_TYPE', 'OP_TYPE', 'OP_SELECT', 'OP_CHECK', 'OP_PRESS_KEY'].includes(e.opcode)
        ).length;

        if (
          RETRYABLE_TRAPS.has(trap.trap_type) &&
          sideEffects === 0 &&
          programText.trim() !== lastFailedProgram &&
          frameStep < maxFrames
        ) {
          lastFailedProgram = programText.trim();
          notifyTabSpotlight(
            tabId,
            true,
            `<div style="color:#f59e0b;">🔄 <b>[Self-Correction]</b> ${escapeHtml(trap.trap_type)} recorded in ledger -> retrying in Frame ${frameStep + 1}...</div>`
          );
          broadcastEvent({
            type: 'HAPPYME_UI_EVENT',
            phase: 'retry_trap',
            tabId,
            frameStep,
            trap
          });
          continue;
        }

        notifyTabSpotlight(
          tabId,
          false,
          `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
          `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
          `<div style="color:#f43f5e;font-weight:700;margin-top:4px;">🚨 [${escapeHtml(trap.trap_type)}] ${escapeHtml(trap.reason)}</div>`
        );
        broadcastEvent({
          type: 'HAPPYME_UI_EVENT',
          phase: 'trapped',
          tabId,
          goal,
          frameStep,
          trap,
          programText,
          frames: traceFrames
        });
        return { ok: true, status: 'TRAPPED', trap, frames: traceFrames };
      }

      // Status is READY (e.g. step 1 clicked a modal trigger without halting) -> continue to next frame
      broadcastEvent({
        type: 'HAPPYME_UI_EVENT',
        phase: 'frame_ready',
        tabId,
        frameStep,
        frames: traceFrames
      });
    }

    return { ok: true, status: 'MAX_FRAMES_REACHED', frames: traceFrames };
  } catch (err) {
    const msg = err?.message || String(err);
    notifyTabSpotlight(
      tabId,
      false,
      `<div style="color:#f43f5e;">❌ <b>Execution Error:</b> ${escapeHtml(msg)}<br/><span style="color:#94a3b8;font-size:11px;">Make sure <code>./product/bin/happyme-daemon start</code> is running on 127.0.0.1:17380.</span></div>`
    );
    broadcastEvent({
      type: 'HAPPYME_UI_EVENT',
      phase: 'error',
      tabId,
      error: msg
    });
    return { ok: false, error: msg };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === 'HAPPYME_CHECK_DAEMON') {
    daemonFetch('/api/health')
      .then(res => sendResponse(res))
      .catch(err => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg.type === 'HAPPYME_OBSERVE_TAB') {
    (async () => {
      try {
        const tabId = msg.tabId || sender?.tab?.id || (await chrome.tabs.query({ active: true, currentWindow: true }))[0]?.id;
        if (!tabId) throw new Error('No active tab found');
        const rawSnap = await ensureContentScript(tabId);
        const obs = await daemonFetch('/api/observe', 'POST', {
          tab_id: String(tabId),
          raw_snapshot: rawSnap
        });
        sendResponse({ ...obs, tabId });
      } catch (err) {
        sendResponse({ ok: false, error: String(err?.message || err) });
      }
    })();
    return true;
  }

  if (msg.type === 'HAPPYME_RUN_GOAL') {
    (async () => {
      try {
        const tabId = msg.tabId || sender?.tab?.id || (await chrome.tabs.query({ active: true, currentWindow: true }))[0]?.id;
        if (!tabId) throw new Error('No active tab found');
        const res = await runGoalLoopOnTab(tabId, msg.goal, msg.maxFrames || 5);
        sendResponse(res);
      } catch (err) {
        sendResponse({ ok: false, error: String(err?.message || err) });
      }
    })();
    return true;
  }

  return false;
});
