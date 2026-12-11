/**
 * HappyMe Side Panel Cockpit Logic
 */

const daemonDot = document.getElementById('daemon-dot');
const daemonLabel = document.getElementById('daemon-label');
const goalInput = document.getElementById('goal-input');
const runBtn = document.getElementById('run-btn');
const observeBtn = document.getElementById('observe-btn');
const hudBtn = document.getElementById('hud-btn');
const latencyBadge = document.getElementById('latency-badge');
const vmStatusBadge = document.getElementById('vm-status-badge');
const traceOutput = document.getElementById('trace-output');
const slotCountBadge = document.getElementById('slot-count-badge');
const slotListEl = document.getElementById('slot-list');

async function getActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function checkDaemonHealth() {
  chrome.runtime.sendMessage({ type: 'HAPPYME_CHECK_DAEMON' }, (res) => {
    if (res && res.ok) {
      daemonDot.classList.add('online');
      daemonLabel.textContent = `Online (${res.device.toUpperCase()})`;
      daemonLabel.style.color = '#22c55e';
    } else {
      daemonDot.classList.remove('online');
      daemonLabel.textContent = 'Daemon Offline (127.0.0.1:17380)';
      daemonLabel.style.color = '#f43f5e';
    }
  });
}

function renderSnapshotSlots(snapshot) {
  if (!snapshot || !Array.isArray(snapshot.slots)) return;
  slotCountBadge.textContent = `${snapshot.slots.length} slots (F${snapshot.frame_id || 1})`;
  if (snapshot.slots.length === 0) {
    slotListEl.innerHTML = `<div style="color:var(--muted);padding:4px;">No interactive slots detected.</div>`;
    return;
  }
  const html = [];
  for (const h of snapshot.ambiguity_hints || []) {
    html.push(`<div class="slot-item" style="color:#f59e0b;">⚠️ [${escapeHtml(h)}]</div>`);
  }
  for (const d of snapshot.disabled_hints || []) {
    html.push(`<div class="slot-item" style="color:#64748b;">🔒 [${escapeHtml(d)}]</div>`);
  }
  for (const s of snapshot.slots) {
    const marker = s.marker ? `<span class="snew">[${s.marker}] </span>` : '';
    const ctx = s.context_path ? ` <span style="color:#64748b;">in:${escapeHtml(s.context_path)}</span>` : '';
    const val = s.value ? ` <span style="color:#22c55e;">val="${escapeHtml(s.value)}"</span>` : '';
    const states = (s.states && s.states.length) ? ` <span style="color:#f59e0b;">[${s.states.join(',')}]</span>` : '';
    html.push(
      `<div class="slot-item">${marker}<span class="sid">#${s.slot_id}</span> <span class="srole">[${escapeHtml(s.role)}]</span> "${escapeHtml(s.name)}"${val}${states}${ctx}</div>`
    );
  }
  slotListEl.innerHTML = html.join('');
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function observeCurrentTab() {
  const tab = await getActiveTab();
  if (!tab?.id) return;
  vmStatusBadge.textContent = 'OBSERVING...';
  chrome.runtime.sendMessage({ type: 'HAPPYME_OBSERVE_TAB', tabId: tab.id }, (res) => {
    if (!res || !res.ok) {
      vmStatusBadge.textContent = 'ERROR';
      traceOutput.textContent = `Observe error: ${res?.error || 'Unknown error'}`;
      return;
    }
    vmStatusBadge.textContent = 'READY';
    renderSnapshotSlots(res.snapshot);
    if (res.snapshot?.dom_diff_hint) {
      traceOutput.textContent = `[Page Title]: ${res.snapshot.title}\n[URL]: ${res.snapshot.url}\n\n[DOM Diff]:\n${res.snapshot.dom_diff_hint}`;
    }
  });
}

async function executeGoal() {
  const goal = (goalInput.value || '').trim();
  if (!goal) return;
  const tab = await getActiveTab();
  if (!tab?.id) return;

  runBtn.disabled = true;
  vmStatusBadge.textContent = 'RUNNING';
  vmStatusBadge.style.color = '#38bdf8';
  traceOutput.textContent = `🎯 Goal: ${goal}\n⏳ Compiling Frame 1 with local Qwen3-0.6B...`;

  chrome.runtime.sendMessage({ type: 'HAPPYME_RUN_GOAL', tabId: tab.id, goal, maxFrames: 5 }, (res) => {
    runBtn.disabled = false;
    if (!res || !res.ok) {
      vmStatusBadge.textContent = 'ERROR';
      vmStatusBadge.style.color = '#f43f5e';
      traceOutput.textContent += `\n\n❌ Error: ${res?.error || 'Execution failed'}`;
      return;
    }
  });
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type !== 'HAPPYME_UI_EVENT') return;

  if (msg.phase === 'compiled' && msg.compiled) {
    const c = msg.compiled;
    latencyBadge.textContent = `${c.latency_ms} ms`;
    renderSnapshotSlots(c.snapshot);
    const regs = Object.entries(c.registers || {}).map(([k, v]) => `$${k}="${v}"`).join(', ');
    traceOutput.textContent =
      `🎯 Goal: ${msg.goal}\n` +
      (regs ? `📦 Registers: ${regs}\n` : '') +
      `\n⚡ [Frame ${msg.frameStep} Compiled (${c.latency_ms}ms)]:\n${c.program_text}\n\n▶️ Executing in live browser tab...`;
  }

  if (msg.phase === 'deferred_halt') {
    if (msg.snapshot) renderSnapshotSlots(msg.snapshot);
    traceOutput.textContent += `\n\n⏳ [Halt Deferred]: ${msg.reason} -> advancing to Frame ${msg.frameStep + 1}...`;
  }

  if (msg.phase === 'done') {
    vmStatusBadge.textContent = 'HALTED_DONE';
    vmStatusBadge.style.color = '#22c55e';
    if (msg.snapshot) renderSnapshotSlots(msg.snapshot);
    const lines = [`🎯 Goal: ${msg.goal}`];
    for (const f of msg.frames || []) {
      lines.push(`\n⚡ [Frame ${f.frameStep} (${f.latencyMs}ms)]:\n${f.programText}`);
      if (f.repair) lines.push(`🔧 [Driver Repair]: ${f.repair}`);
      for (const e of f.ledgerEntries || []) {
        lines.push(`🛠️ ${e.opcode} ${e.semantic_target} => ${e.outcome}`);
      }
    }
    lines.push(`\n✅ [HALTED_DONE] Completed in ${msg.frameStep} frame(s)!`);
    traceOutput.textContent = lines.join('\n');
  }

  if (msg.phase === 'trapped') {
    vmStatusBadge.textContent = 'TRAPPED';
    vmStatusBadge.style.color = '#f43f5e';
    const t = msg.trap || {};
    traceOutput.textContent += `\n\n🚨 [SYSTEM-1 TRAP -> ESCALATED TO SYSTEM-2]\nType  : ${t.trap_type}\nReason: ${t.reason}`;
  }

  if (msg.phase === 'error') {
    vmStatusBadge.textContent = 'ERROR';
    vmStatusBadge.style.color = '#f43f5e';
    traceOutput.textContent += `\n\n❌ ${msg.error}`;
  }
});

runBtn.addEventListener('click', executeGoal);
goalInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    executeGoal();
  }
});

observeBtn.addEventListener('click', observeCurrentTab);

hudBtn.addEventListener('click', async () => {
  const tab = await getActiveTab();
  if (!tab?.id) return;
  chrome.tabs.sendMessage(tab.id, { type: 'HAPPYME_TOGGLE_BADGES' }, (res) => {
    if (res && res.ok) {
      hudBtn.style.borderColor = res.visible ? '#38bdf8' : '#334155';
      hudBtn.style.color = res.visible ? '#38bdf8' : '#f8fafc';
    }
  });
});

document.querySelectorAll('#site-Presets .chip').forEach(chip => {
  chip.addEventListener('click', async () => {
    const targetUrl = chip.getAttribute('data-url');
    const goal = chip.getAttribute('data-goal');
    goalInput.value = goal;
    const tab = await getActiveTab();
    if (!tab?.id) return;
    if (!tab.url || !tab.url.startsWith(targetUrl)) {
      traceOutput.textContent = `🌐 Navigating current tab to ${targetUrl} ...`;
      await chrome.tabs.update(tab.id, { url: targetUrl });
      setTimeout(() => executeGoal(), 2200);
    } else {
      executeGoal();
    }
  });
});

checkDaemonHealth();
setInterval(checkDaemonHealth, 4000);
observeCurrentTab();
