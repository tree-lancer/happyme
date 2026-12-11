"""Browser Perception Layer: Framework-Agnostic AXTree + Interactive Slot Extractor.

Why this flattens React / Vue / Angular / Vanilla DOM differences:
- Instead of feeding raw HTML tags or brittle CSS classes (`<div class="css-1dbjc4n">`),
  we execute a deterministic in-page inspection + CDP Accessibility pass that:
  1. Computes the WAI-ARIA / Accessibility role (`button`, `textbox`, `link`, `combobox`, `checkbox`, `tab`, `menuitem`, etc.)
     and accessible name (`aria-label`, `aria-labelledby`, associated `<label>`, `innerText`, `title`, `placeholder`).
  2. Filters out invisible, zero-area (`w==0 or h==0`), `aria-hidden="true"`, or occluded nodes.
  3. If a modal/dialog (`role="dialog"`, `aria-modal="true"`, or high-z-index active modal) is open,
     tags elements inside the modal with `in:dialog[...]` context path so the model distinguishes background vs modal buttons.
  4. Stamps each interactive slot with a deterministic attribute `data-bvm-slot="<id>"` in the live DOM so
     Playwright can execute actions with O(1) exact targeting without XPath/CSS fragility.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .types import BoundingBox, GENERIC_SLOT_NAMES, PageSnapshot, SlotNode


# In-page JavaScript probe that normalizes React/Vue/WebComponents/Vanilla DOM into
# a canonical list of interactive & key semantic slots with computed ARIA roles, states,
# enclosing landmark/dialog context, and stable backend fingerprints.
_JS_EXTRACT_SLOTS = r"""
() => {
  // Clean previous slot markers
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

  // Element tags that only paint a graphic (icon glyph), never carrying text of their own.
  const GRAPHIC_TAGS = ['svg', 'path', 'g', 'use', 'circle', 'rect', 'line', 'polyline', 'polygon',
                        'ellipse', 'defs', 'lineargradient', 'stop', 'img', 'canvas'];

  // True when every descendant of `el` is a pure graphic primitive: i.e. this element paints an icon,
  // it is not a layout container wrapping real content.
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

  // Does this element already sit inside a slot we collected (icon inside an icon-button, span inside a button)?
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
    // Any element the browser reports as pointer-interactive is a clickable affordance,
    // regardless of framework, CSS-module hashing or tag name (`div`, `span`, `li`, ...).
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
      // Only trust `title` if it is NOT a duplicate of dynamic `placeholder` (e.g. Bilibili sets both title & placeholder to trending query)
      if (titleAttr && titleAttr !== placeholderAttr) return titleAttr;
      const nameAttr = (el.getAttribute('name') || '').trim();
      if (nameAttr) return nameAttr;
      // Do NOT promote dynamic `placeholder` (e.g. Bilibili trending query "耿同学讲故事") as the control's accessible name!
      // Instead, infer a clean semantic role name ("搜索框" or "输入框") and preserve `placeholder` in the separate `hint="..."` field.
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

    // Real accessibility signal for icon-only controls: `<svg><title>Search</title></svg>`
    const svgTitle = el.querySelector('svg > title')?.textContent;
    if (svgTitle && svgTitle.trim()) return svgTitle.trim().slice(0, 80);

    // A pointer-interactive element that only paints a graphic has NO authored label.
    // Report the affordance honestly instead of guessing what the icon means from CSS class names.
    if (isPointerCursor(el) && isGraphicOnly(el)) return '图标按钮';
    return '';
  };

  const DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"], dialog[open], .modal.open, .modal-active, [data-modal-active="true"], .tutorial-popover, .shepherd-element, .driver-popover, .introjs-tooltip, .ant-tour, .el-tour__content';

  // Containers that define a slot's spatial scope (used for [+NEW] and ambiguity grouping).
  const CONTAINER_SELECTOR = '[role="dialog"], [role="alertdialog"], [role="region"], [role="tabpanel"], [role="listbox"], ' +
    '[role="menu"], [role="grid"], dialog[open], form, nav, header, footer, aside, table, ul, ol, section, article, ' +
    '.tutorial-popover, .shepherd-element, .driver-popover, .introjs-tooltip, .ant-tour, .el-tour__content';

  // ---------------------------------------------------------------------------
  // Capability flags. These describe what the DOM *can do*, never what a site
  // happens to call it, so they transfer to unseen sites unchanged.
  // ---------------------------------------------------------------------------
  const NON_TEXT_INPUT_TYPES = ['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image',
                                'range', 'color', 'hidden', 'date', 'time', 'submit'];

  const isEditableControl = (el) => {
    const tag = el.tagName.toLowerCase();
    if (tag === 'textarea') return true;
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      return !NON_TEXT_INPUT_TYPES.includes(t);
    }
    if (el.isContentEditable) return true;
    const r = (el.getAttribute('role') || '').toLowerCase();
    // A role-based textbox that has no real <input>/<textarea> descendant is a contenteditable proxy.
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

  // HTML implicit submission, minus the parts that depend on page copy:
  //   - type=search always submits on Enter
  //   - enterkeyhint in {search, go, send, done} is the authored signal for "Enter commits"
  //   - a text control inside a form that owns a submit control implicitly submits on Enter
  //   - a single-field form implicitly submits on Enter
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

  // Stable identity of the nearest structural container a slot lives in. Two frames see the same
  // `container_key` as long as that container stays mounted, so a slot whose container_key is unknown
  // in the previous frame is genuinely a *new region* (dialog opened, dropdown expanded, list inserted),
  // whereas a sibling that merely turned visible inside a mounted container keeps its old key.
  const computeContainerKey = (el) => {
    const c = el.closest(CONTAINER_SELECTOR);
    if (!c || c === el) return 'root';
    const tag = c.tagName.toLowerCase();
    const idPart = c.id ? `#${c.id}` : '';
    const cls = (typeof c.className === 'string' ? c.className : '').trim().split(/\s+/).slice(0, 2).join('.');
    const aria = (c.getAttribute('aria-label') || c.getAttribute('role') || '').trim();
    return `${tag}${idPart}${cls ? '.' + cls : ''}|${aria}`;
  };

  // Detect active modal/dialog
  let activeModal = null;
  let activeDialogSig = '';
  const dialogs = Array.from(document.querySelectorAll(DIALOG_SELECTOR)).filter(isVisible);
  if (dialogs.length > 0) {
    const topDialog = dialogs[dialogs.length - 1];
    const h = topDialog.querySelector('h1, h2, h3, h4, [role="heading"], .modal-title, .tutorial-step-title');
    activeModal = h ? h.innerText.trim() : (topDialog.getAttribute('aria-label') || 'Dialog');
    // Content digest of the dialog itself: when a wizard advances (1/4 -> 2/4, new body copy, new button set)
    // this string changes even though the dialog container persists. Used by the halt post-condition check.
    activeDialogSig = (topDialog.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 160);
  }

  // Detect live alerts / status / toasts
  const alerts = [];
  document.querySelectorAll('[role="alert"], [role="status"], .toast, [data-toast]').forEach(el => {
    if (isVisible(el)) {
      const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (t) alerts.push(t.slice(0, 120));
    }
  });

  // Collect candidate elements
  const allElements = Array.from(document.querySelectorAll('*'));
  const slots = [];
  let slotIdx = 0;

  for (const el of allElements) {
    if (!isVisible(el)) continue;
    if (insideCollectedSlot(el)) continue;  // icon glyph / inner span of an already-stamped control
    const role = inferRole(el);
    const isStatusText = el.hasAttribute('data-bvm-track') || ['heading', 'status', 'alert'].includes(role);
    if (!role && !isStatusText) continue;

    // Skip non-interactive structural container roles (list, listitem, row, region, group, dialog, landmarks)
    // Their semantic context is already captured in child slots via computeContextPath (`in:item[...]`, `in:dialog[...]`)!
    if (['list', 'listitem', 'row', 'rowgroup', 'region', 'group', 'navigation', 'main', 'banner', 'contentinfo', 'complementary', 'form', 'search', 'toolbar', 'tablist', 'tabpanel', 'article', 'dialog', 'alertdialog'].includes(role) && !el.hasAttribute('onclick')) {
      continue;
    }

    // Skip non-interactive headings unless explicitly marked or inside a small card
    if (role === 'heading' && !el.hasAttribute('data-bvm-track')) continue;

    const name = computeAccessibleName(el);
    const tag = el.tagName.toLowerCase();
    // Skip nameless non-input ghost links/buttons/icons (e.g. empty background `<a>` or unlabelled SVG wrappers)
    if (!name && !['input', 'textarea', 'select'].includes(tag)) {
      continue;
    }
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
    if (el.getAttribute('aria-Expanded') === 'false') states.push('collapsed');
    if (el.getAttribute('aria-selected') === 'true') states.push('selected');
    if (document.activeElement === el) states.push('focused');
    if (el.required || el.getAttribute('aria-required') === 'true') states.push('required');

    const rect = el.getBoundingClientRect();
    const contextPath = computeContextPath(el);
    const containerKey = computeContainerKey(el);
    const placeholder = (el.getAttribute('placeholder') || '').trim();
    const ownerDialog = el.closest(DIALOG_SELECTOR);
    const capability = {
      editable: isEditableControl(el),
      input_type: tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '',
      form_owner: computeFormOwner(el),
      submits_on_enter: computeSubmitsOnEnter(el),
      in_dialog: !!(ownerDialog && isVisible(ownerDialog))
    };

    // Assign deterministic DOM marker for O(1) Playwright locator targeting
    const currentSlotId = slotIdx++;
    el.setAttribute('data-bvm-slot', String(currentSlotId));

    const idAttr = el.id ? `#${el.id}` : '';
    const backendKey = `${role}|${name}|${contextPath}|${idAttr}`;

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
      backend_key: backendKey,
      tag_name: tag,
      context_path: contextPath,
      container_key: containerKey,
      editable: capability.editable,
      input_type: capability.input_type,
      form_owner: capability.form_owner,
      submits_on_enter: capability.submits_on_enter,
      in_dialog: capability.in_dialog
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
"""


def normalize_ax_snapshot(raw_data: Dict[str, Any], frame_id: int) -> PageSnapshot:
    """Convert raw JS/CDP extraction dict into a strongly-typed PageSnapshot."""
    slots: List[SlotNode] = []
    for item in raw_data.get("slots", []):
        bbox_raw = item.get("bbox")
        bbox = (
            BoundingBox(
                x=int(bbox_raw["x"]),
                y=int(bbox_raw["y"]),
                w=int(bbox_raw["w"]),
                h=int(bbox_raw["h"]),
            )
            if bbox_raw
            else None
        )
        slots.append(
            SlotNode(
                slot_id=int(item["slot_id"]),
                role=str(item["role"]),
                name=str(item["name"]),
                value=str(item.get("value", "")),
                placeholder=str(item.get("placeholder", "")),
                states=list(item.get("states", [])),
                bbox=bbox,
                dom_selector=str(item.get("dom_selector", "")),
                backend_key=str(item.get("backend_key", "")),
                tag_name=str(item.get("tag_name", "")),
                context_path=str(item.get("context_path", "")),
                container_key=str(item.get("container_key", "")),
                editable=bool(item.get("editable", False)),
                input_type=str(item.get("input_type", "")),
                form_owner=str(item.get("form_owner", "")),
                submits_on_enter=bool(item.get("submits_on_enter", False)),
                in_dialog=bool(item.get("in_dialog", False)),
            )
        )

    vp = raw_data.get("viewport", [1280, 720])
    return PageSnapshot(
        frame_id=frame_id,
        url=str(raw_data.get("url", "")),
        title=str(raw_data.get("title", "")),
        viewport=(int(vp[0]), int(vp[1])),
        scroll_y=int(raw_data.get("scroll_y", 0)),
        max_scroll_y=int(raw_data.get("max_scroll_y", 0)),
        slots=slots,
        active_Modal_or_dialog=raw_data.get("active_modal"),
        alerts_or_toasts=list(raw_data.get("alerts", [])),
    )


class AXTreeExtractor:
    """Extracts normalized PageSnapshot from a Playwright Page."""

    def __init__(self) -> None:
        self._frame_counter = 0

    def extract(self, page: Any, frame_id: Optional[int] = None) -> PageSnapshot:
        """Run in-page AX/DOM slot extraction and return normalized PageSnapshot."""
        if frame_id is None:
            self._frame_counter += 1
            frame_id = self._frame_counter
        else:
            self._frame_counter = max(self._frame_counter, frame_id)

        raw_data = page.evaluate(_JS_EXTRACT_SLOTS)
        return normalize_ax_snapshot(raw_data, frame_id=frame_id)
