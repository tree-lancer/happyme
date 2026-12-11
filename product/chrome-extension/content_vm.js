/**
 * HappyMe In-Page Browser Micro-VM (Content Script)
 * -------------------------------------------------
 * Runs directly inside the user's real Chrome tabs:
 *  1. Extracts normalized AXTree slots (`extractPageSnapshot`) identical to `browser_vm/ax_extractor.py`
 *  2. Renders live `#slot_id` HUD badges & action spotlight overlays
 *  3. Provides an in-page Spotlight Command Bar (`Option+K` / `Alt+K` or floating pill)
 *  4. Executes compiled Micro-Assembly (`OP_ASSERT_*`, `OP_CLICK`, `OP_CLEAR_AND_TYPE`, `OP_SELECT`,
 *     `OP_CHECK`, `OP_PRESS_KEY`, `OP_SCROLL`, `OP_HALT_DONE`, `OP_TRAP_ESCALATE`) with deterministic
 *     driver repairs (`TRAP_UNCOMMITTED_INPUT` -> Enter, `TRAP_ELEMENT_NOT_EDITABLE` -> Click).
 */

(() => {
  if (window.__HAPPYME_VM_INSTALLED__) return;
  window.__HAPPYME_VM_INSTALLED__ = true;

  // =========================================================================
  // 1. Canonical AXTree + Interactive Slot Extractor (1:1 with ax_extractor.py)
  // =========================================================================
  function extractPageSnapshot() {
    document.querySelectorAll('[data-bvm-slot]').forEach(el => el.removeAttribute('data-bvm-slot'));

    const isVisible = (el) => {
      if (!el || !(el instanceof Element)) return false;
      if (el.closest('[data-bvm-ignore="true"]')) return false;
      if (el.getAttribute('aria-hidden') === 'true') return false;
      const selfStyle = window.getComputedStyle(el);
      if (selfStyle.pointerEvents === 'none') return false;
      for (let cur = el; cur && cur instanceof Element; cur = cur.parentElement) {
        if (cur.hasAttribute('hidden') || cur.getAttribute('aria-hidden') === 'true') return false;
        const st = window.getComputedStyle(cur);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) {
          return false;
        }
      }
      const rect = el.getBoundingClientRect();
      if (rect.width < 2 || rect.height < 2) return false;
      return true;
    };

    const GRAPHIC_TAGS = [
      'svg', 'path', 'g', 'use', 'circle', 'rect', 'line', 'polyline', 'polygon',
      'ellipse', 'defs', 'lineargradient', 'stop', 'img', 'canvas'
    ];

    const isGraphicOnly = (el) => {
      const kids = el.querySelectorAll('*');
      if (kids.length === 0) return false;
      for (const k of kids) {
        if (!GRAPHIC_TAGS.includes(k.tagName.toLowerCase())) return false;
        if ((k.innerText || '').trim()) return false;
      }
      return true;
    };

    const isPointerCursor = (el) => window.getComputedStyle(el).cursor === 'pointer';

    const insideCollectedSlot = (el) => {
      const ancestor = el.parentElement ? el.parentElement.closest('[data-bvm-slot]') : null;
      return ancestor !== null && ancestor !== el;
    };

    const inferRole = (el) => {
      const explicitRole = (el.getAttribute('role') || '').trim().toLowerCase();
      if (explicitRole) return explicitRole;
      const tag = el.tagName.toLowerCase();
      if (tag === 'button') return 'button';
      if (tag === 'a' && el.hasAttribute('href')) return 'link';
      if (tag === 'select') return 'combobox';
      if (tag === 'textarea') return 'textbox';
      if (tag === 'input') {
        const type = (el.getAttribute('type') || 'text').toLowerCase();
        if (['button', 'submit', 'reset'].includes(type)) return 'button';
        if (type === 'checkbox') return 'checkbox';
        if (type === 'radio') return 'radio';
        const clsAndId = `${el.id || ''} ${el.className || ''} ${el.closest('form')?.className || ''}`.toLowerCase();
        if (type === 'search' || clsAndId.includes('search') || el.closest('[role="search"]')) return 'searchbox';
        if (type === 'number') return 'spinbutton';
        return 'textbox';
      }
      if (tag === 'summary') return 'button';
      if (el.hasAttribute('onclick') || el.getAttribute('tabindex') === '0') {
        return 'button';
      }
      if (isPointerCursor(el) && isGraphicOnly(el)) {
        return 'button';
      }
      return '';
    };

    const computeAccessibleName = (el) => {
      const ariaLabel = el.getAttribute('aria-label');
      if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();

      const labelledBy = el.getAttribute('aria-labelledby');
      if (labelledBy) {
        const parts = labelledBy.split(/\s+/).map(id => {
          const ref = document.getElementById(id);
          return ref ? (ref.innerText || ref.textContent || '').trim() : '';
        }).filter(Boolean);
        if (parts.length) return parts.join(' ');
      }

      const tag = el.tagName.toLowerCase();
      if (['input', 'textarea', 'select'].includes(tag)) {
        if (el.id) {
          const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
          if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
        }
        const parentLabel = el.closest('label');
        if (parentLabel) {
          const clone = parentLabel.cloneNode(true);
          clone.querySelectorAll('input,textarea,select').forEach(c => c.remove());
          const txt = (clone.innerText || clone.textContent || '').trim();
          if (txt) return txt;
        }
        const type = (el.getAttribute('type') || '').toLowerCase();
        if (['button', 'submit', 'reset'].includes(type) && el.value) {
          return el.value.trim();
        }
        const placeholderAttr = (el.getAttribute('placeholder') || '').trim();
        const titleAttr = (el.getAttribute('title') || '').trim();
        if (titleAttr && titleAttr !== placeholderAttr) return titleAttr;
        const nameAttr = (el.getAttribute('name') || '').trim();
        if (nameAttr) return nameAttr;
        const clsAndId = `${el.id || ''} ${typeof el.className === 'string' ? el.className : ''} ${el.closest('form')?.className || ''}`.toLowerCase();
        if (type === 'search' || clsAndId.includes('search') || el.closest('[role="search"]')) {
          return '搜索框';
        }
        return tag === 'select' ? '下拉选择' : '输入框';
      }

      const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (text) return text.slice(0, 80);

      const title = el.getAttribute('title');
      if (title && title.trim()) return title.trim();

      const imgAlt = el.querySelector('img[alt]')?.getAttribute('alt');
      if (imgAlt && imgAlt.trim()) return imgAlt.trim().slice(0, 80);

      const svgTitle = el.querySelector('svg > title')?.textContent;
      if (svgTitle && svgTitle.trim()) return svgTitle.trim().slice(0, 80);

      if (isPointerCursor(el) && isGraphicOnly(el)) return '图标按钮';
      return '';
    };

    const DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"], dialog[open], .modal.open, .modal-active, [data-modal-active="true"], .tutorial-popover, .shepherd-element, .driver-popover, .introjs-tooltip, .ant-tour, .el-tour__content';
    const CONTAINER_SELECTOR = '[role="dialog"], [role="alertdialog"], [role="region"], [role="tabpanel"], [role="listbox"], ' +
      '[role="menu"], [role="grid"], dialog[open], form, nav, header, footer, aside, table, ul, ol, section, article, ' +
      '.tutorial-popover, .shepherd-element, .driver-popover, .introjs-tooltip, .ant-tour, .el-tour__content';

    const NON_TEXT_INPUT_TYPES = [
      'button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image',
      'range', 'color', 'hidden', 'date', 'time'
    ];

    const isEditableControl = (el) => {
      const tag = el.tagName.toLowerCase();
      if (tag === 'textarea') return true;
      if (tag === 'input') {
        const t = (el.getAttribute('type') || 'text').toLowerCase();
        return !NON_TEXT_INPUT_TYPES.includes(t);
      }
      if (el.isContentEditable) return true;
      const r = (el.getAttribute('role') || '').toLowerCase();
      if (['textbox', 'searchbox', 'combobox', 'spinbutton'].includes(r)) {
        return el.querySelector('input, textarea') === null;
      }
      return false;
    };

    const computeFormOwner = (el) => {
      const f = el.closest('form');
      if (!f) return '';
      if (f.id) return `form#${f.id}`;
      const cls = (typeof f.className === 'string' ? f.className : '').trim().split(/\s+/)[0] || '';
      return `form[${f.getAttribute('aria-label') || cls || f.tagName.toLowerCase()}]`;
    };

    const computeSubmitsOnEnter = (el) => {
      if (!isEditableControl(el)) return false;
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      if (type === 'search') return true;
      const role = (el.getAttribute('role') || '').toLowerCase();
      if (role === 'searchbox') return true;
      const hint = (el.getAttribute('enterkeyhint') || '').toLowerCase();
      if (['search', 'go', 'send', 'done'].includes(hint)) return true;
      if (el.closest('[role="search"], search')) return true;
      const f = el.closest('form');
      if (f) {
        if (f.querySelector('button[type="submit"], input[type="submit"], button:not([type])')) return true;
        const fields = f.querySelectorAll('input:not([type="hidden"]), textarea');
        return fields.length === 1;
      }
      const dlg = el.closest(DIALOG_SELECTOR);
      if (dlg && role === 'combobox') {
        const fields = dlg.querySelectorAll('input:not([type="hidden"]), textarea');
        if (fields.length === 1) return true;
      }
      return false;
    };

    const computeContextPath = (el) => {
      const ctxParts = [];
      const dialog = el.closest(DIALOG_SELECTOR);
      if (dialog && isVisible(dialog)) {
        const dTitleEl = dialog.querySelector('h1, h2, h3, h4, [role="heading"], .modal-title, .dialog-title, .tutorial-step-title');
        const dTitle = dTitleEl ? (dTitleEl.innerText || '').trim().slice(0, 24) : (dialog.getAttribute('aria-label') || 'modal');
        ctxParts.push(`dialog[${dTitle}]`);
      }
      const row = el.closest('tr, [role="row"], [role="listitem"], .card-item, [data-item-name]');
      if (row && row !== el) {
        const itemName = row.getAttribute('data-item-name') ||
          (row.querySelector('[data-role="title"], h3, h4, strong, .item-title')?.innerText || '').trim().slice(0, 24);
        if (itemName) ctxParts.push(`item[${itemName}]`);
      }
      const landmark = el.closest('nav, header, footer, form, [role="navigation"], [role="search"]');
      if (landmark && !ctxParts.length) {
        const lmName = landmark.getAttribute('aria-label') || landmark.tagName.toLowerCase();
        ctxParts.push(lmName);
      }
      return ctxParts.join('/');
    };

    const computeContainerKey = (el) => {
      const c = el.closest(CONTAINER_SELECTOR);
      if (!c || c === el) return 'root';
      const tag = c.tagName.toLowerCase();
      const idPart = c.id ? `#${c.id}` : '';
      const cls = (typeof c.className === 'string' ? fCls(c) : '').trim().split(/\s+/).slice(0, 2).join('.');
      const aria = (c.getAttribute('aria-label') || c.getAttribute('role') || '').trim();
      return `${tag}${idPart}${cls ? '.' + cls : ''}|${aria}`;
    };

    function fCls(c) {
      return typeof c.className === 'string' ? c.className : '';
    }

    let activeModal = null;
    const dialogs = Array.from(document.querySelectorAll(DIALOG_SELECTOR)).filter(isVisible);
    if (dialogs.length > 0) {
      const topDialog = dialogs[dialogs.length - 1];
      const h = topDialog.querySelector('h1, h2, h3, h4, [role="heading"], .modal-title, .tutorial-step-title');
      activeModal = h ? h.innerText.trim() : (topDialog.getAttribute('aria-label') || 'Dialog');
    }

    const alerts = [];
    document.querySelectorAll('[role="alert"], [role="status"], .toast, [data-toast]').forEach(el => {
      if (isVisible(el)) {
        const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (t) alerts.push(t.slice(0, 120));
      }
    });

    const allElements = Array.from(document.querySelectorAll('*'));
    const slots = [];
    let slotIdx = 0;

    for (const el of allElements) {
      if (!isVisible(el)) continue;
      if (insideCollectedSlot(el)) continue;
      const role = inferRole(el);
      const isStatusText = el.hasAttribute('data-bvm-track') || ['heading', 'status', 'alert'].includes(role);
      if (!role && !isStatusText) continue;

      if (['list', 'listitem', 'row', 'rowgroup', 'region', 'group', 'navigation', 'main', 'banner', 'contentinfo', 'complementary', 'form', 'search', 'toolbar', 'tablist', 'tabpanel', 'article', 'dialog', 'alertdialog'].includes(role) && !el.hasAttribute('onclick')) {
        continue;
      }
      if (role === 'heading' && !el.hasAttribute('data-bvm-track')) continue;

      const name = computeAccessibleName(el);
      const tag = el.tagName.toLowerCase();
      if (!name && !['input', 'textarea', 'select'].includes(tag)) continue;

      let value = '';
      if (tag === 'select') {
        const selOpt = el.options[el.selectedIndex];
        value = selOpt ? (selOpt.text || selOpt.value || '').trim() : (el.value || '');
      } else if (['input', 'textarea'].includes(tag)) {
        const type = (el.getAttribute('type') || 'text').toLowerCase();
        if (!['button', 'submit', 'reset', 'checkbox', 'radio'].includes(type)) {
          value = el.value || '';
        }
      } else if (el.hasAttribute('data-value')) {
        value = el.getAttribute('data-value') || '';
      }

      const states = [];
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') states.push('disabled');
      if (el.readOnly || el.getAttribute('aria-readonly') === 'true') states.push('readonly');
      if (el.checked || el.getAttribute('aria-checked') === 'true') states.push('checked');
      if (el.getAttribute('aria-expanded') === 'true') states.push('expanded');
      if (el.getAttribute('aria-expanded') === 'false') states.push('collapsed');
      if (el.getAttribute('aria-selected') === 'true') states.push('selected');
      if (document.activeElement === el) states.push('focused');
      if (el.required || el.getAttribute('aria-required') === 'true') states.push('required');

      const rect = el.getBoundingClientRect();
      const contextPath = computeContextPath(el);
      const containerKey = computeContainerKey(el);
      const placeholder = (el.getAttribute('placeholder') || '').trim();
      const ownerDialog = el.closest(DIALOG_SELECTOR);
      const currentSlotId = slotIdx++;
      el.setAttribute('data-bvm-slot', String(currentSlotId));
      const idAttr = el.id ? `#${el.id}` : '';

      slots.push({
        slot_id: currentSlotId,
        role: role || 'text',
        name: name,
        value: String(value),
        placeholder: placeholder,
        states: states,
        bbox: {
          x: Math.round(rect.left),
          y: Math.round(rect.top),
          w: Math.round(rect.width),
          h: Math.round(rect.height)
        },
        dom_selector: `[data-bvm-slot="${currentSlotId}"]`,
        backend_key: `${role}|${name}|${contextPath}|${idAttr}`,
        tag_name: tag,
        context_path: contextPath,
        container_key: containerKey,
        editable: isEditableControl(el),
        input_type: tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '',
        form_owner: computeFormOwner(el),
        submits_on_enter: computeSubmitsOnEnter(el),
        in_dialog: !!(ownerDialog && isVisible(ownerDialog))
      });
    }

    const maxScrollY = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    return {
      url: window.location.href,
      title: document.title || '',
      viewport: [window.innerWidth, window.innerHeight],
      scroll_y: Math.round(window.scrollY),
      max_scroll_y: Math.round(maxScrollY),
      active_modal: activeModal,
      alerts: alerts,
      slots: slots
    };
  }

  // =========================================================================
  // 2. Visual HUD Layer (Slot Badges + Action Spotlight + Spotlight Command Bar)
  // =========================================================================
  let hudBadgesVisible = false;
  let lastSnapshot = null;

  function ensureHudRoot() {
    let root = document.getElementById('__happyme_hud_root__');
    if (!root) {
      root = document.createElement('div');
      root.id = '__happyme_hud_root__';
      root.setAttribute('data-bvm-ignore', 'true');
      root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483645;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,monospace;';
      document.documentElement.appendChild(root);
    }
    return root;
  }

  function clearHudBadges() {
    const root = ensureHudRoot();
    root.querySelectorAll('.hm-slot-badge, .hm-action-box').forEach(n => n.remove());
  }

  function renderSlotBadges(slots) {
    clearHudBadges();
    if (!hudBadgesVisible || !Array.isArray(slots)) return;
    const root = ensureHudRoot();
    for (const s of slots) {
      if (!s.bbox || s.bbox.w <= 0 || s.bbox.h <= 0) continue;
      if (s.bbox.y + s.bbox.h < 0 || s.bbox.y > window.innerHeight) continue;
      const badge = document.createElement('div');
      badge.className = 'hm-slot-badge';
      const isDis = (s.states || []).includes('disabled');
      const bg = isDis ? '#64748b' : (s.editable ? '#0ea5e9' : '#10b981');
      badge.style.cssText = `
        position:fixed;
        left:${Math.max(2, s.bbox.x)}px;
        top:${Math.max(2, s.bbox.y - 16)}px;
        background:${bg};
        color:#fff;
        font-size:10px;
        font-weight:700;
        padding:1px 5px;
        border-radius:4px;
        box-shadow:0 2px 6px rgba(0,0,0,0.35);
        white-space:nowrap;
        pointer-events:none;
      `;
      badge.textContent = `#${s.slot_id} ${s.role}`;
      root.appendChild(badge);
    }
  }

  async function highlightElementAction(el, labelText, kind = 'mutate', pauseMs = 380) {
    if (!el) return;
    const root = ensureHudRoot();
    root.querySelectorAll('.hm-action-box').forEach(n => n.remove());
    el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    const rect = el.getBoundingClientRect();
    const color = kind === 'assert' ? '#38bdf8' : (kind === 'trap' ? '#f43f5e' : '#22c55e');
    const box = document.createElement('div');
    box.className = 'hm-action-box';
    box.style.cssText = `
      position:fixed;
      left:${Math.max(0, rect.left - 4)}px;
      top:${Math.max(0, rect.top - 4)}px;
      width:${rect.width + 8}px;
      height:${rect.height + 8}px;
      border:2.5px solid ${color};
      border-radius:6px;
      background:${color}18;
      box-shadow:0 0 18px ${color}66;
      pointer-events:none;
      transition:all 0.15s ease;
    `;
    const tag = document.createElement('div');
    tag.style.cssText = `
      position:absolute;
      left:0;
      top:-24px;
      background:${color};
      color:#090d16;
      font-size:11px;
      font-weight:700;
      padding:2px 8px;
      border-radius:4px;
      white-space:nowrap;
      box-shadow:0 2px 8px rgba(0,0,0,0.4);
    `;
    tag.textContent = labelText;
    box.appendChild(tag);
    root.appendChild(box);
    if (pauseMs > 0) {
      await new Promise(r => setTimeout(r, pauseMs));
    }
  }

  // =========================================================================
  // 3. In-Page Micro-VM Instruction Executor
  // =========================================================================
  function setNativeValue(el, value) {
    const tag = el.tagName.toLowerCase();
    const proto = tag === 'textarea' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) {
      setter.call(el, value);
    } else {
      el.value = value;
    }
    el.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, data: value, inputType: 'insertText' }));
    el.dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));
  }

  function triggerEnterSubmit(activeEl) {
    const target = activeEl || document.activeElement || document.body;
    const evInit = { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true };
    const kdPrevented = !target.dispatchEvent(new KeyboardEvent('keydown', evInit));
    target.dispatchEvent(new KeyboardEvent('keypress', evInit));
    target.dispatchEvent(new KeyboardEvent('keyup', evInit));

    // In a content script, synthetic KeyboardEvents are untrusted (`isTrusted=false`),
    // so native HTML `<form>` or custom search bars may not auto-submit on synthetic keydown alone.
    // If the page did not already navigate or handle it via keydown listener, trigger the form or search button!
    if (!kdPrevented && target instanceof Element) {
      const form = target.closest('form');
      if (form) {
        const submitBtn = form.querySelector('button[type="submit"], input[type="submit"], .nav-search-btn, [aria-label*="Search"], [aria-label*="搜索"]');
        if (submitBtn && submitBtn instanceof HTMLElement) {
          submitBtn.click();
          return;
        }
        try {
          if (typeof form.requestSubmit === 'function') {
            form.requestSubmit();
            return;
          }
          form.submit();
          return;
        } catch (_) {}
      }
      // Check adjacent search button inside role="search" container
      const searchContainer = target.closest('[role="search"], .nav-search-content, .search-bar');
      if (searchContainer) {
        const btn = searchContainer.querySelector('button, [role="button"]');
        if (btn && btn instanceof HTMLElement && btn !== target) {
          btn.click();
        }
      }
    }
  }

  function formatSemanticTarget(slot) {
    if (!slot) return '';
    const ctx = slot.context_path ? ` in:${slot.context_path}` : '';
    return `[${slot.role} "${slot.name}"${ctx}]`;
  }

  async function executeSingleInstruction(inst, slotsById, pendingCommits, lastTypedHolder) {
    const op = inst.opcode;
    const slotId = inst.slot_id;
    const argStr = inst.arg_str || '';
    const slot = slotId !== null && slotId !== undefined ? slotsById.get(slotId) : null;
    const el = slot ? document.querySelector(`[data-bvm-slot="${slot.slot_id}"]`) : null;

    if (op === 'OP_TRAP_ESCALATE') {
      return {
        trap: { trap_type: 'TRAP_MODEL_ESCALATE', reason: argStr || 'Model escalated to System 2', failed_instruction: inst.raw_line },
        entry: { opcode: op, semantic_target: 'System2', arg_summary: `reason="${argStr}"`, outcome: 'TRAP_MODEL_ESCALATE' }
      };
    }

    if (op === 'OP_HALT_DONE') {
      const pendingKeys = Object.keys(pendingCommits);
      if (pendingKeys.length > 0) {
        const pendingSlot = pendingCommits[pendingKeys[0]];
        return {
          trap: {
            trap_type: 'TRAP_UNCOMMITTED_INPUT',
            reason: `Typed value in #${pendingSlot.slot_id} ("${pendingSlot.name}") was never committed`,
            failed_instruction: inst.raw_line,
            repair: 'OP_PRESS_KEY "Enter"',
            resume_instructions: [
              { opcode: 'OP_PRESS_KEY', slot_id: null, arg_str: 'Enter', raw_line: 'OP_PRESS_KEY "Enter"' },
              inst
            ]
          },
          entry: { opcode: op, semantic_target: formatSemanticTarget(pendingSlot), arg_summary: '', outcome: 'TRAP_UNCOMMITTED_INPUT' }
        };
      }
      return {
        halted: true,
        entry: { opcode: op, semantic_target: '', arg_summary: `summary="${argStr || 'Goal completed'}"`, outcome: 'HALTED_DONE' }
      };
    }

    if (op === 'OP_WAIT_MS') {
      const ms = Math.max(0, Math.min(inst.arg_int || 200, 5000));
      await new Promise(r => setTimeout(r, ms));
      return { entry: { opcode: op, semantic_target: 'timer', arg_summary: `${ms}ms`, outcome: 'OK' } };
    }

    if (op === 'OP_SCROLL') {
      const dir = (argStr || 'down').toLowerCase();
      const px = Math.abs(inst.arg_int || 350);
      window.scrollBy({ top: dir === 'down' ? px : -px, behavior: 'smooth' });
      await new Promise(r => setTimeout(r, 250));
      return { entry: { opcode: op, semantic_target: 'viewport', arg_summary: `${dir} ${px}px`, outcome: 'OK' } };
    }

    if (op === 'OP_PRESS_KEY') {
      const keyName = argStr || 'Enter';
      if (keyName.toLowerCase() === 'enter') {
        triggerEnterSubmit(lastTypedHolder.el);
        for (const k of Object.keys(pendingCommits)) delete pendingCommits[k];
      } else {
        const target = lastTypedHolder.el || document.activeElement || document.body;
        target.dispatchEvent(new KeyboardEvent('keydown', { key: keyName, bubbles: true }));
        target.dispatchEvent(new KeyboardEvent('keyup', { key: keyName, bubbles: true }));
      }
      await new Promise(r => setTimeout(r, 350));
      return { entry: { opcode: op, semantic_target: 'keyboard', arg_summary: `key="${keyName}"`, outcome: 'OK' } };
    }

    // Slot-based instructions
    if (!slot || !el) {
      return {
        trap: {
          trap_type: 'TRAP_SLOT_OUT_OF_BOUNDS',
          reason: `Slot #${slotId} does not exist in current view`,
          failed_instruction: inst.raw_line
        },
        entry: { opcode: op, semantic_target: `#${slotId}`, arg_summary: argStr, outcome: 'TRAP_SLOT_OUT_OF_BOUNDS' }
      };
    }

    if (op === 'OP_ASSERT_EXISTS') {
      await highlightElementAction(el, `ASSERT #${slot.slot_id} "${argStr}"`, 'assert', 220);
      const actual = `${slot.name} ${slot.placeholder || ''} ${slot.context_path || ''}`.toLowerCase();
      const expected = argStr.trim().toLowerCase();
      if (expected && !actual.includes(expected)) {
        return {
          trap: {
            trap_type: 'TRAP_ASSERTION_FAILED',
            reason: `Slot #${slot.slot_id} name "${slot.name}" does not match expected substring "${argStr}"`,
            failed_instruction: inst.raw_line
          },
          entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `expect="${argStr}"`, outcome: `TRAP_ASSERTION_FAILED (actual="${slot.name}")` }
        };
      }
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `expect="${argStr}"`, outcome: 'OK' } };
    }

    if (op === 'OP_ASSERT_ENABLED') {
      await highlightElementAction(el, `ASSERT_ENABLED #${slot.slot_id}`, 'assert', 180);
      if ((slot.states || []).includes('disabled') || el.disabled) {
        return {
          trap: {
            trap_type: 'TRAP_ASSERTION_FAILED',
            reason: `Slot #${slot.slot_id} ("${slot.name}") is disabled`,
            failed_instruction: inst.raw_line
          },
          entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: '', outcome: 'TRAP_ASSERTION_FAILED (disabled)' }
        };
      }
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: '', outcome: 'OK (enabled)' } };
    }

    if (op === 'OP_ASSERT_VALUE') {
      if (!String(slot.value || '').includes(argStr)) {
        return {
          trap: {
            trap_type: 'TRAP_ASSERTION_FAILED',
            reason: `Slot #${slot.slot_id} value "${slot.value}" != expected "${argStr}"`,
            failed_instruction: inst.raw_line
          },
          entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `expect="${argStr}"`, outcome: 'TRAP_ASSERTION_FAILED' }
        };
      }
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `expect="${argStr}"`, outcome: 'OK' } };
    }

    // Mutating actions require enabled slot
    if ((slot.states || []).includes('disabled') || el.disabled) {
      return {
        trap: {
          trap_type: 'TRAP_ELEMENT_NOT_INTERACTABLE',
          reason: `Slot #${slot.slot_id} ("${slot.name}") is disabled`,
          failed_instruction: inst.raw_line
        },
        entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: argStr, outcome: 'TRAP_ELEMENT_NOT_INTERACTABLE' }
      };
    }

    if (op === 'OP_CLICK') {
      await highlightElementAction(el, `CLICK #${slot.slot_id} "${slot.name}"`, 'mutate', 320);
      // If an `<a>` link has `target="_blank"`, open in current tab so the in-tab session follows seamlessly
      if (el.tagName.toLowerCase() === 'a' && el.getAttribute('target') === '_blank' && el.href) {
        el.removeAttribute('target');
      }
      el.focus?.();
      el.click();
      for (const k of Object.keys(pendingCommits)) {
        const t = pendingCommits[k];
        if ((t.form_owner && t.form_owner === slot.form_owner) || (t.container_key && t.container_key === slot.container_key)) {
          delete pendingCommits[k];
        }
      }
      await new Promise(r => setTimeout(r, 320));
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: '', outcome: 'OK (clicked)' } };
    }

    if (op === 'OP_CLEAR_AND_TYPE' || op === 'OP_TYPE') {
      if (!slot.editable && op === 'OP_CLEAR_AND_TYPE') {
        return {
          trap: {
            trap_type: 'TRAP_ELEMENT_NOT_EDITABLE',
            reason: `#${slot.slot_id} ([${slot.role}] "${slot.name}") is not a text field; clicking it first reveals the editable control`,
            failed_instruction: inst.raw_line,
            repair: `OP_CLICK #${slot.slot_id}`,
            resume_instructions: [
              { opcode: 'OP_CLICK', slot_id: slot.slot_id, arg_str: null, raw_line: `OP_CLICK #${slot.slot_id}` }
            ]
          },
          entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `text="${argStr}"`, outcome: 'TRAP_ELEMENT_NOT_EDITABLE' }
        };
      }
      await highlightElementAction(el, `TYPE #${slot.slot_id} "${argStr}"`, 'mutate', 320);
      el.focus?.();
      if (el.isContentEditable && !['input', 'textarea'].includes(el.tagName.toLowerCase())) {
        el.innerText = argStr;
        el.dispatchEvent(new InputEvent('input', { bubbles: true }));
      } else {
        setNativeValue(el, argStr);
      }
      slot.value = argStr;
      lastTypedHolder.el = el;

      let commitNote = '';
      if (inst.commit === 'enter') {
        await new Promise(r => setTimeout(r, 120));
        triggerEnterSubmit(el);
        delete pendingCommits[slot.form_owner || `#${slot.slot_id}`];
        commitNote = ', committed=enter';
      } else if (slot.submits_on_enter) {
        if (inst.commit === 'none') {
          commitNote = ', held (commit=none)';
        } else {
          pendingCommits[slot.form_owner || `#${slot.slot_id}`] = slot;
          commitNote = ', uncommitted';
        }
      }
      await new Promise(r => setTimeout(r, 250));
      return {
        entry: {
          opcode: op,
          semantic_target: formatSemanticTarget(slot),
          arg_summary: `text="${argStr}"`,
          outcome: `OK (val="${argStr}"${commitNote})`
        }
      };
    }

    if (op === 'OP_SELECT') {
      await highlightElementAction(el, `SELECT #${slot.slot_id} "${argStr}"`, 'mutate', 280);
      if (el.tagName.toLowerCase() === 'select') {
        let matched = false;
        for (const opt of Array.from(el.options)) {
          if (opt.value === argStr || opt.text.trim() === argStr || opt.text.includes(argStr)) {
            el.value = opt.value;
            matched = true;
            break;
          }
        }
        if (!matched) el.value = argStr;
        el.dispatchEvent(new Event(' input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      } else {
        el.click();
      }
      slot.value = argStr;
      await new Promise(r => setTimeout(r, 200));
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: `option="${argStr}"`, outcome: `OK (selected="${argStr}")` } };
    }

    if (op === 'OP_CHECK' || op === 'OP_UNCHECK') {
      const wantChecked = op === 'OP_CHECK';
      await highlightElementAction(el, `${op} #${slot.slot_id}`, 'mutate', 250);
      if (Boolean(el.checked) !== wantChecked) {
        el.click();
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }
      await new Promise(r => setTimeout(r, 180));
      return { entry: { opcode: op, semantic_target: formatSemanticTarget(slot), arg_summary: '', outcome: wantChecked ? 'OK (checked)' : 'OK (unchecked)' } };
    }

    return {
      trap: { trap_type: 'TRAP_ILLEGAL_INSTRUCTION', reason: `Unhandled opcode ${op}`, failed_instruction: inst.raw_line },
      entry: { opcode: op, semantic_target: '', arg_summary: '', outcome: 'TRAP_ILLEGAL_INSTRUCTION' }
    };
  }

  async function executeInstructionBurst(instructions, rawSlots) {
    const slotsById = new Map((rawSlots || []).map(s => [s.slot_id, s]));
    const pendingCommits = {};
    const lastTypedHolder = { el: null };
    const ledgerEntries = [];
    let halted = false;
    let activeTrap = null;
    let repairApplied = null;

    const runList = async (instList) => {
      for (let i = 0; i < instList.length; i++) {
        const res = await executeSingleInstruction(instList[i], slotsById, pendingCommits, lastTypedHolder);
        if (res.entry) ledgerEntries.push(res.entry);
        if (res.trap) {
          return { trap: res.trap, faultIdx: i };
        }
        if (res.halted) {
          halted = true;
          break;
        }
      }
      return { trap: null, faultIdx: -1 };
    };

    const firstPass = await runList(instructions);
    if (firstPass.trap) {
      const t = firstPass.trap;
      if (t.resume_instructions && t.resume_instructions.length > 0) {
        repairApplied = t.repair;
        // Replace the intermediate trap ledger entry with the deterministic repair execution
        if (ledgerEntries.length > 0) ledgerEntries.pop();
        const secondPass = await runList(t.resume_instructions);
        if (secondPass.trap) {
          activeTrap = secondPass.trap;
        }
      } else {
        activeTrap = t;
      }
    }

    setTimeout(() => {
      const root = document.getElementById('__happyme_hud_root__');
      if (root) root.querySelectorAll('.hm-action-box').forEach(n => n.remove());
    }, 900);

    return {
      status: activeTrap ? 'TRAPPED' : (halted ? 'HALTED_DONE' : 'READY'),
      trap: activeTrap,
      repair: repairApplied,
      ledger_entries: ledgerEntries
    };
  }

  // =========================================================================
  // 4. In-Page Spotlight Command Bar (`Alt+K` / Floating Pill)
  // =========================================================================
  let spotlightEl = null;
  let pillEl = null;
  let isExecuting = false;

  function createSpotlightUI() {
    if (spotlightEl) return;

    // 4.1 Floating bottom-right launcher pill
    pillEl = document.createElement('div');
    pillEl.setAttribute('data-bvm-ignore', 'true');
    pillEl.style.cssText = `
      position:fixed;
      right:18px;
      bottom:18px;
      z-index:2147483646;
      background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);
      color:#f8fafc;
      border:1px solid rgba(56,189,248,0.45);
      border-radius:999px;
      padding:7px 14px;
      font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
      font-size:12px;
      font-weight:600;
      display:flex;
      align-items:center;
      gap:7px;
      cursor:pointer;
      box-shadow:0 8px 24px rgba(0,0,0,0.35);
      user-select:none;
      transition:transform 0.15s ease,border-color 0.15s ease;
    `;
    pillEl.innerHTML = `<span style="color:#38bdf8;font-size:14px;">⚡</span><span>HappyMe VM</span><kbd style="background:#334155;color:#94a3b8;padding:1px 5px;border-radius:4px;font-size:10px;">⌥K</kbd>`;
    pillEl.addEventListener('mouseenter', () => { pillEl.style.transform = 'translateY(-2px)'; pillEl.style.borderColor = '#38bdf8'; });
    pillEl.addEventListener('mouseleave', () => { pillEl.style.transform = 'none'; pillEl.style.borderColor = 'rgba(56,189,248,0.45)'; });
    pillEl.addEventListener('click', () => toggleSpotlight(true));
    document.documentElement.appendChild(pillEl);

    // 4.2 Spotlight Command Bar Modal
    spotlightEl = document.createElement('div');
    spotlightEl.setAttribute('data-bvm-ignore', 'true');
    spotlightEl.style.cssText = `
      position:fixed;
      top:14%;
      left:50%;
      transform:translateX(-50%);
      width:min(640px, 92vw);
      z-index:2147483647;
      background:rgba(15,23,42,0.95);
      backdrop-filter:blur(16px);
      border:1px solid rgba(56,189,248,0.5);
      border-radius:14px;
      box-shadow:0 24px 60px rgba(0,0,0,0.55);
      color:#f8fafc;
      font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
      display:none;
      overflow:hidden;
    `;
    spotlightEl.innerHTML = `
      <div style="padding:12px 16px;border-bottom:1px solid rgba(148,163,184,0.18);display:flex;align-items:center;gap:10px;">
        <span style="font-size:18px;">⚡</span>
        <input id="hm-spotlight-input" type="text" placeholder="输入自然语言指令让 Qwen3-0.6B 在当前页面执行（如：搜索「影视飓风」 / 打开定价页面）..."
          style="flex:1;background:transparent;border:none;outline:none;color:#f8fafc;font-size:14px;font-weight:500;" />
        <button id="hm-spotlight-badges" title="显示/隐藏页面 #slot 角标"
          style="background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:6px;padding:4px 8px;font-size:11px;cursor:pointer;">#Slots</button>
        <button id="hm-spotlight-run"
          style="background:#0284c7;color:#fff;border:none;border-radius:6px;padding:5px 12px;font-size:12px;font-weight:600;cursor:pointer;">执行 ↵</button>
      </div>
      <div id="hm-spotlight-status" style="padding:10px 16px;font-size:12px;color:#cbd5e1;max-height:240px;overflow-y:auto;display:none;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;line-height:1.5;"></div>
    `;
    document.documentElement.appendChild(spotlightEl);

    const inputEl = spotlightEl.querySelector('#hm-spotlight-input');
    const runBtn = spotlightEl.querySelector('#hm-spotlight-run');
    const badgeBtn = spotlightEl.querySelector('#hm-spotlight-badges');

    const submitGoal = () => {
      const goal = (inputEl.value || '').trim();
      if (!goal || isExecuting) return;
      runGoalFromPage(goal);
    };

    inputEl.addEventListener('keydown', (e) => {
      e.stopPropagation();
      if (e.key === 'Enter') {
        e.preventDefault();
        submitGoal();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        toggleSpotlight(false);
      }
    });
    runBtn.addEventListener('click', submitGoal);
    badgeBtn.addEventListener('click', () => {
      hudBadgesVisible = !hudBadgesVisible;
      badgeBtn.style.color = hudBadgesVisible ? '#38bdf8' : '#94a3b8';
      badgeBtn.style.borderColor = hudBadgesVisible ? '#38bdf8' : '#334155';
      const snap = extractPageSnapshot();
      renderSlotBadges(snap.slots);
    });

    window.addEventListener('keydown', (e) => {
      if ((e.altKey && e.code === 'KeyK') || ((e.metaKey || e.ctrlKey) && e.shiftKey && e.code === 'KeyK')) {
        e.preventDefault();
        toggleSpotlight();
      }
    }, true);
  }

  function toggleSpotlight(forceState) {
    createSpotlightUI();
    const show = typeof forceState === 'boolean' ? forceState : (spotlightEl.style.display === 'none');
    spotlightEl.style.display = show ? 'block' : 'none';
    if (show) {
      const inp = spotlightEl.querySelector('#hm-spotlight-input');
      inp?.focus();
      inp?.select();
    }
  }

  function updateSpotlightLog(htmlContent) {
    createSpotlightUI();
    const box = spotlightEl.querySelector('#hm-spotlight-status');
    if (!box) return;
    box.style.display = 'block';
    box.innerHTML = htmlContent;
  }

  const DAEMON_ORIGIN = 'http://127.0.0.1:17380';
  const RETRYABLE_TRAPS = new Set([
    'TRAP_ASSERTION_FAILED',
    'TRAP_SLOT_OUT_OF_BOUNDS',
    'TRAP_ILLEGAL_INSTRUCTION',
    'TRAP_ELEMENT_NOT_EDITABLE'
  ]);

  async function runDirectInPageLoop(goal, maxFrames = 5) {
    const tabId = window.__HAPPYME_TAB_ID__ || (window.__HAPPYME_TAB_ID__ = 'page_' + Math.random().toString(36).slice(2, 8));
    let pendingClientLedger = [];
    let lastFailedProgram = '';

    for (let frameStep = 1; frameStep <= maxFrames; frameStep++) {
      const rawSnap = extractPageSnapshot();
      lastSnapshot = rawSnap;
      if (hudBadgesVisible) renderSlotBadges(rawSnap.slots);

      updateSpotlightLog(
        `<div style="color:#38bdf8;">⚡ <b>[Frame ${frameStep}]</b> Compiling across <b>${rawSnap.slots.length}</b> slots with Qwen3-0.6B...</div>`
      );

      const resp = await fetch(`${DAEMON_ORIGIN}/api/compile_step`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          tab_id: tabId,
          goal,
          frame_step: frameStep,
          reset_session: frameStep === 1,
          raw_snapshot: rawSnap,
          ledger_append: pendingClientLedger
        })
      });
      const compiled = await resp.json();
      pendingClientLedger = [];

      if (!compiled.ok) {
        updateSpotlightLog(`<div style="color:#f43f5e;">❌ Daemon error: ${escapeHtml(compiled.error || 'Unknown')}</div>`);
        return;
      }

      const programText = compiled.program_text || '';
      const latMs = compiled.latency_ms || 0;

      if (compiled.parse_trap) {
        const pt = compiled.parse_trap;
        updateSpotlightLog(`<div style="color:#f43f5e;">🚨 <b>${escapeHtml(pt.trap_type)}</b>: ${escapeHtml(pt.reason)}</div>`);
        return;
      }

      updateSpotlightLog(
        `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
        `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
        `<div style="color:#38bdf8;">▶️ Executing in browser DOM...</div>`
      );

      const execResult = await executeInstructionBurst(compiled.instructions || [], rawSnap.slots);
      pendingClientLedger = (execResult.ledger_entries || []).map(e => ({
        ...e,
        frame_id: compiled.frame_id
      }));

      const postSnap = extractPageSnapshot();
      lastSnapshot = postSnap;
      if (hudBadgesVisible) renderSlotBadges(postSnap.slots);

      const ledgerHtml = (execResult.ledger_entries || [])
        .map(e => `<div>🛠️ ${escapeHtml(e.opcode)} ${escapeHtml(e.semantic_target)} => <b>${escapeHtml(e.outcome)}</b></div>`)
        .join('');

      if (execResult.status === 'HALTED_DONE') {
        const hResp = await fetch(`${DAEMON_ORIGIN}/api/evaluate_halt`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            tab_id: tabId,
            frame_step: frameStep,
            raw_snapshot: postSnap,
            ledger_append: pendingClientLedger
          })
        });
        const haltEval = await hResp.json();
        pendingClientLedger = [];

        if (haltEval.ok && !haltEval.accepted && frameStep < maxFrames) {
          updateSpotlightLog(
            `<div style="color:#f59e0b;">⏳ <b>[Halt Deferred]</b> ${escapeHtml(haltEval.reason)} -> continuing to Frame ${frameStep + 1}...</div>`
          );
          continue;
        }

        updateSpotlightLog(
          `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
          `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
          ledgerHtml +
          `<div style="color:#22c55e;margin-top:6px;font-weight:700;">✅ [HALTED_DONE] Goal completed in ${frameStep} frame(s)!</div>`
        );
        return;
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
          updateSpotlightLog(
            `<div style="color:#f59e0b;">🔄 <b>[Self-Correction]</b> ${escapeHtml(trap.trap_type)} -> retrying in Frame ${frameStep + 1}...</div>`
          );
          continue;
        }

        updateSpotlightLog(
          `<div style="color:#a855f7;margin-bottom:4px;">⚡ <b>[Frame ${frameStep} · ${latMs}ms]</b></div>` +
          `<pre style="margin:0 0 6px 0;padding:6px 8px;background:#090d16;border-radius:6px;color:#e2e8f0;white-space:pre-wrap;">${escapeHtml(programText)}</pre>` +
          `<div style="color:#f43f5e;font-weight:700;margin-top:4px;">🚨 [${escapeHtml(trap.trap_type)}] ${escapeHtml(trap.reason)}</div>`
        );
        return;
      }
    }
  }

  async function runGoalFromPage(goal) {
    isExecuting = true;
    updateSpotlightLog(`<div style="color:#38bdf8;">🧠 Compiling goal with local Qwen3-0.6B Micro-VM: <b>${escapeHtml(goal)}</b> ...</div>`);
    const hasExtensionRuntime = typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id;
    if (hasExtensionRuntime) {
      try {
        chrome.runtime.sendMessage({ type: 'HAPPYME_RUN_GOAL', goal }, (_resp) => {
          isExecuting = false;
          if (chrome.runtime.lastError) {
            runDirectInPageLoop(goal).finally(() => { isExecuting = false; });
          }
        });
        return;
      } catch (_) {}
    }
    try {
      await runDirectInPageLoop(goal);
    } catch (err) {
      updateSpotlightLog(`<div style="color:#f43f5e;">❌ Error: ${escapeHtml(String(err))}</div>`);
    } finally {
      isExecuting = false;
    }
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  // =========================================================================
  // 5. Message Bridge with Background Service Worker & Side Panel
  // =========================================================================
  if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
      if (msg.type === 'HAPPYME_EXTRACT_SNAPSHOT') {
        const snap = extractPageSnapshot();
        lastSnapshot = snap;
        if (hudBadgesVisible) renderSlotBadges(snap.slots);
        sendResponse({ ok: true, raw_snapshot: snap });
        return true;
      }

      if (msg.type === 'HAPPYME_TOGGLE_BADGES') {
        hudBadgesVisible = typeof msg.visible === 'boolean' ? msg.visible : !hudBadgesVisible;
        const snap = extractPageSnapshot();
        renderSlotBadges(snap.slots);
        sendResponse({ ok: true, visible: hudBadgesVisible, slot_count: snap.slots.length });
        return true;
      }

      if (msg.type === 'HAPPYME_TOGGLE_SPOTLIGHT') {
        toggleSpotlight();
        sendResponse({ ok: true });
        return true;
      }

      if (msg.type === 'HAPPYME_SPOTLIGHT_PROGRESS') {
        isExecuting = Boolean(msg.running);
        if (msg.html) updateSpotlightLog(msg.html);
        sendResponse({ ok: true });
        return true;
      }

      if (msg.type === 'HAPPYME_EXECUTE_BURST') {
        const snap = lastSnapshot || extractPageSnapshot();
        executeInstructionBurst(msg.instructions || [], snap.slots)
          .then(result => {
            const postSnap = extractPageSnapshot();
            lastSnapshot = postSnap;
            if (hudBadgesVisible) renderSlotBadges(postSnap.slots);
            sendResponse({ ok: true, result, post_snapshot: postSnap });
          })
          .catch(err => {
            sendResponse({ ok: false, error: String(err) });
          });
        return true; // async response
      }
      return false;
    });
  }

  // Initialize floating pill on load
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', createSpotlightUI);
  } else {
    createSpotlightUI();
  }
})();
