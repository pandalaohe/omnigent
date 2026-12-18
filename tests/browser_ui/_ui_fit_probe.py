"""DOM/geometry probe for squeezed inputs, clipped popups, truncation, and unbounded cards."""

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

DefectKind = Literal["squeezed-input", "clipped-popup", "blind-truncation", "unbounded-card"]
FindingKey = tuple[str, str, DefectKind, str]


@dataclass(frozen=True, slots=True)
class UiFitFinding:
    """One measured UI-fit defect on a surface and viewport."""

    kind: DefectKind
    surface: str
    viewport: str
    signature: str
    detail: str
    selector_hint: str
    text_sample: str = ""
    rect: dict[str, float] | None = None
    usable_width: float | None = None
    font_size: float | None = None
    scroll_width: int | None = None
    client_width: int | None = None
    scroll_height: int | None = None
    client_height: int | None = None
    has_title: bool = False
    has_tooltip: bool = False
    in_popup: bool = False

    def key(self) -> FindingKey:
        return (self.surface, self.viewport, self.kind, self.signature)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_PROBE_JS = r"""async (args) => {
    const {
        scopeSelector,
        tolerance,
        minInputUsablePx,
        minInputFontMultiple,
        minShortNumericPx,
        minHexInputPx,
        minSelectUsablePx,
        maxCardViewportRatio,
    } = args;

    await document.fonts.ready;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));

    const rootScope = scopeSelector
        ? document.querySelector(scopeSelector)
        : document.body;
    if (!rootScope) {
        return {
            findings: [],
            scope_missing: true,
            viewport: {width: window.innerWidth, height: window.innerHeight},
        };
    }

    const styles = new Map();
    const styleOf = (el) => {
        if (!styles.has(el)) styles.set(el, getComputedStyle(el));
        return styles.get(el);
    };

    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        if (el.closest('[inert], [hidden], [aria-hidden="true"], .sr-only')) return false;
        const css = styleOf(el);
        if (css.display === 'none' || css.visibility === 'hidden') return false;
        if (parseFloat(css.opacity) === 0) return false;
        if (css.clipPath === 'inset(50%)' || /^rect\(0px,\s*0px,\s*0px,\s*0px\)$/.test(css.clip)) {
            return false;
        }
        if (typeof el.checkVisibility === 'function') {
            if (!el.checkVisibility({visibilityProperty: true, opacityProperty: true})) {
                return false;
            }
        }
        const rect = el.getBoundingClientRect();
        if (!(rect.width > 0.5 && rect.height > 0.5)) return false;
        for (let p = el.parentElement; p && p !== document.documentElement; p = p.parentElement) {
            const pcss = styleOf(p);
            if ((pcss.overflowX === 'hidden' || pcss.overflowX === 'clip') && p.clientWidth <= 1) {
                return false;
            }
            if (
                (pcss.overflowY === 'hidden' || pcss.overflowY === 'clip')
                && p.clientHeight <= 1
            ) {
                return false;
            }
            if (p === document.body) break;
        }
        return true;
    };

    const norm = (value) => (value || '').replace(/\s+/g, ' ').trim();

    const selectorHintOf = (el) => {
        if (!el) return '';
        const parts = [];
        const tid = el.getAttribute('data-testid');
        const slot = el.getAttribute('data-slot');
        const role = el.getAttribute('role');
        const aria = el.getAttribute('aria-label');
        const nameAttr = el.getAttribute('name');
        const placeholder = el.getAttribute('placeholder');
        parts.push(el.localName);
        if (tid) parts.push(`[data-testid="${tid}"]`);
        if (slot) parts.push(`[data-slot="${slot}"]`);
        if (role) parts.push(`[role="${role}"]`);
        if (aria) parts.push(`[aria-label="${aria.slice(0, 40)}"]`);
        else if (nameAttr) parts.push(`[name="${nameAttr.slice(0, 32)}"]`);
        else if (placeholder) parts.push(`[placeholder="${placeholder.slice(0, 32)}"]`);
        return parts.join('');
    };

    const signatureOf = (kind, el, labelText) => {
        const tid = el.getAttribute('data-testid');
        const aria = norm(el.getAttribute('aria-label'));
        const slot = el.getAttribute('data-slot');
        const role = el.getAttribute('role');
        const ph = norm(el.getAttribute('placeholder'));
        const nameAttr = norm(el.getAttribute('name'));
        const tag = el.localName;
        const cleanText = norm(labelText).replace(/\b\d{1,2}:\d{2}\b/g, 'HH:MM').slice(0, 36);
        if (kind === 'squeezed-input') {
            let assocLabel = '';
            if (!tid && !aria && !ph && !nameAttr) {
                if (el.id) {
                    const forLabel = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (forLabel) assocLabel = norm(forLabel.textContent);
                }
                if (!assocLabel) {
                    const wrappingLabel = el.closest('label');
                    if (wrappingLabel) assocLabel = norm(wrappingLabel.textContent);
                }
            }
            const idPart = (
                tid || aria || ph || nameAttr || el.id || assocLabel || cleanText
                || (slot || role || tag)
            );
            return `${tag}:${idPart}`;
        }
        if (kind === 'clipped-popup') {
            const idPart = tid || aria || slot || role || cleanText || tag;
            return `${tag}:${idPart}`;
        }
        if (kind === 'unbounded-card') {
            const idPart = tid || slot || role || tag;
            return `${idPart}:${cleanText || 'card'}`;
        }
        const ownerBtn = el.closest(
            'button, a, [role="menuitem"], [role="option"], [role="tab"], [cmdk-item]'
        );
        const ownerAria = ownerBtn ? norm(ownerBtn.getAttribute('aria-label')) : '';
        const ownerTid = ownerBtn ? ownerBtn.getAttribute('data-testid') : '';
        const anchor = tid || ownerTid || aria || ownerAria || slot || tag;
        return `${anchor}:${cleanText || 'text'}`;
    };

    const clipAncestors = (el, stopAt) => {
        const clips = [];
        for (let p = el.parentElement; p && p !== document.documentElement; p = p.parentElement) {
            if (stopAt && stopAt !== document.body && !stopAt.contains(p) && p !== stopAt) break;
            const css = styleOf(p);
            if (css.display === 'inline' || css.display === 'contents') continue;
            const ox = css.overflowX;
            const oy = css.overflowY;
            const cx = ox === 'hidden' || ox === 'clip';
            const cy = oy === 'hidden' || oy === 'clip';
            const sx = (
                (ox === 'auto' || ox === 'scroll')
                && p.scrollWidth > p.clientWidth + tolerance
            );
            const sy = (
                (oy === 'auto' || oy === 'scroll')
                && p.scrollHeight > p.clientHeight + tolerance
            );
            if (cx || cy || sx || sy) {
                const b = p.getBoundingClientRect();
                const left = b.left + p.clientLeft;
                const top = b.top + p.clientTop;
                clips.push({
                    el: p,
                    cx, cy, sx, sy,
                    left, top,
                    right: left + p.clientWidth,
                    bottom: top + p.clientHeight,
                });
            }
            if (p === stopAt) break;
        }
        return clips;
    };

    const isInHorizontalScroller = (el, stopAt) => {
        for (
            let p = el.parentElement;
            p && p !== stopAt && p !== document.documentElement;
            p = p.parentElement
        ) {
            const css = styleOf(p);
            if (
                (css.overflowX === 'auto' || css.overflowX === 'scroll')
                && p.scrollWidth > p.clientWidth + tolerance
            ) {
                return true;
            }
            if (css.overflowX === 'hidden' || css.overflowX === 'clip') {
                return false;
            }
        }
        return false;
    };

    const revealBoundary = [
        'section',
        'main',
        'table',
        'ul',
        'ol',
        '[data-slot="dialog-content"]',
        '[data-slot="popover-content"]',
        '[role="dialog"]',
        '[role="menu"]',
    ].join(', ');

    const hasTitleReveal = (el, fullText, stopAt) => {
        const target = norm(fullText).toLowerCase();
        if (!target) return false;
        for (let cur = el; cur && cur !== stopAt; cur = cur.parentElement) {
            const t = norm(cur.getAttribute('title')).toLowerCase();
            if (t && t.includes(target)) {
                return true;
            }
            if (cur.matches(revealBoundary)) break;
        }
        return false;
    };

    const hasInteractiveReveal = (el, stopAt) => {
        const tipSel = [
            '[data-slot="tooltip-trigger"]',
            '[data-slot="hover-card-trigger"]',
            '[data-slot="popover-trigger"]',
        ].join(', ');
        for (let cur = el; cur && cur !== stopAt; cur = cur.parentElement) {
            if (cur.matches(tipSel)) {
                return true;
            }
            if (norm(cur.getAttribute('data-tooltip'))) {
                return true;
            }
            const describedBy = cur.getAttribute('aria-describedby');
            if (describedBy) {
                for (const id of describedBy.split(/\s+/)) {
                    const target = id ? document.getElementById(id) : null;
                    if (target && norm(target.textContent)) return true;
                }
            }
            if (cur.matches(revealBoundary)) break;
        }
        return false;
    };

    const findings = [];
    const seenKeys = new Set();
    const pushFinding = (f) => {
        const k = `${f.kind}|${f.signature}|${f.in_popup ? 1 : 0}`;
        if (seenKeys.has(k)) return;
        seenKeys.add(k);
        findings.push(f);
    };

    // 1. Discover open popups / menus / dialogs across document.body.
    const popupSelector = [
        '[data-slot="popover-content"]',
        '[data-slot="dropdown-menu-content"]',
        '[data-slot="dropdown-menu-sub-content"]',
        '[data-slot="select-content"]',
        '[data-slot="context-menu-content"]',
        '[data-slot="hover-card-content"]',
        '[data-slot="dialog-content"]',
        '[role="dialog"]',
        '[role="alertdialog"]',
        '[role="menu"]',
        '[role="listbox"]',
        '[role="tooltip"]',
        '[data-quick-pick-dialog]',
        '[data-testid="chat-find-bar"]',
        '.usage-drawer',
        '.tb-side-panel',
        '.rt-connection-popover',
        '[data-composer-popover]',
    ].join(',');

    const openPopups = [];
    const popupSet = new Set();
    for (const el of document.querySelectorAll(popupSelector)) {
        if (el.getAttribute('data-state') === 'closed') continue;
        if (!isVisible(el)) continue;
        // Skip inner listbox/dialog wrapper if already covered by an immediate outer shell.
        const outerSel = [
            '[data-quick-pick-dialog]',
            '[data-slot="dialog-content"]',
            '[role="dialog"]',
            '[data-slot="popover-content"]',
            '[data-slot="dropdown-menu-content"]',
            '[data-slot="select-content"]',
            '[data-slot="context-menu-content"]',
            '[role="menu"]',
        ].join(', ');
        const outerDialog = el.parentElement?.closest(outerSel);
        if (
            outerDialog
            && (el.matches('[role="listbox"]') || el.matches('[data-slot="dialog-content"]'))
        ) {
            continue;
        }
        if (!popupSet.has(el)) {
            popupSet.add(el);
            openPopups.push(el);
        }
    }

    const inspectPopup = (popup) => {
        const rect = popup.getBoundingClientRect();
        const css = styleOf(popup);
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        const issues = [];

        const overflowEdges = [];
        if (rect.left < -tolerance) overflowEdges.push(`left -${Math.round(-rect.left)}px`);
        if (rect.right > vw + tolerance) {
            overflowEdges.push(`right +${Math.round(rect.right - vw)}px`);
        }
        if (rect.top < -tolerance) overflowEdges.push(`top -${Math.round(-rect.top)}px`);
        if (rect.bottom > vh + tolerance) {
            overflowEdges.push(`bottom +${Math.round(rect.bottom - vh)}px`);
        }
        if (overflowEdges.length) {
            issues.push(`off-screen (${overflowEdges.join(', ')})`);
        }

        // Ancestor overflow:hidden/clip clipping.
        for (const anc of clipAncestors(popup, document.body)) {
            const cutX = (
                anc.cx && (rect.left < anc.left - tolerance || rect.right > anc.right + tolerance)
            );
            const cutY = (
                anc.cy && (rect.top < anc.top - tolerance || rect.bottom > anc.bottom + tolerance)
            );
            if (cutX || cutY) {
                issues.push(`clipped by ancestor ${selectorHintOf(anc.el)}`);
                break;
            }
        }

        // Self-clipping (overflow hidden/clip without scrollable inner viewport).
        const hasScrollChildY = Array.from(popup.querySelectorAll('*')).some((c) => {
            const cc = styleOf(c);
            return (cc.overflowY === 'auto' || cc.overflowY === 'scroll') && c.clientHeight > 0;
        });
        const hasScrollChildX = Array.from(popup.querySelectorAll('*')).some((c) => {
            const cc = styleOf(c);
            return (cc.overflowX === 'auto' || cc.overflowX === 'scroll') && c.clientWidth > 0;
        });
        if ((css.overflowY === 'hidden' || css.overflowY === 'clip')
            && popup.scrollHeight > popup.clientHeight + tolerance && !hasScrollChildY) {
            issues.push(`self-clips vertically (${popup.scrollHeight} > ${popup.clientHeight}px)`);
        }
        if ((css.overflowX === 'hidden' || css.overflowX === 'clip')
            && popup.scrollWidth > popup.clientWidth + tolerance && !hasScrollChildX) {
            issues.push(`self-clips horizontally (${popup.scrollWidth} > ${popup.clientWidth}px)`);
        }

        const isTooltip = popup.matches('[role="tooltip"]');
        if (rect.width < 40 || (!isTooltip && rect.height < 20)) {
            issues.push(`collapsed box (${Math.round(rect.width)}x${Math.round(rect.height)}px)`);
        }

        // Occlusion check at up to 5 visible inset sample points.
        const visLeft = Math.max(0, rect.left);
        const visRight = Math.min(vw, rect.right);
        const visTop = Math.max(0, rect.top);
        const visBottom = Math.min(vh, rect.bottom);
        if (visRight - visLeft >= 12 && visBottom - visTop >= 12) {
            const w = visRight - visLeft;
            const h = visBottom - visTop;
            const maxR = Math.min(
                Math.max(
                    parseFloat(css.borderTopLeftRadius) || 0,
                    parseFloat(css.borderTopRightRadius) || 0,
                    parseFloat(css.borderBottomLeftRadius) || 0,
                    parseFloat(css.borderBottomRightRadius) || 0,
                ),
                Math.min(w, h) * 0.25,
            );
            const dx = Math.max(Math.min(8, w / 4), Math.min(w / 4, maxR * 0.45 + 4));
            const dy = Math.max(Math.min(8, h / 4), Math.min(h / 4, maxR * 0.45 + 4));
            const points = [
                [(visLeft + visRight) / 2, (visTop + visBottom) / 2],
                [visLeft + dx, visTop + dy],
                [visRight - dx, visTop + dy],
                [visLeft + dx, visBottom - dy],
                [visRight - dx, visBottom - dy],
            ];
            let occludedPoints = 0;
            let occluderHint = '';
            for (const [px, py] of points) {
                const stack = document.elementsFromPoint(px, py);
                for (const topEl of stack) {
                    if (topEl === popup || popup.contains(topEl)) break;
                    // Higher open popup/modal/menu on top is valid stacking.
                    const higherPopup = openPopups.some(
                        (other) => other !== popup && (other === topEl || other.contains(topEl))
                    );
                    if (higherPopup) {
                        break;
                    }
                    const tcss = styleOf(topEl);
                    if (
                        tcss.pointerEvents === 'none'
                        || parseFloat(tcss.opacity) === 0
                        || tcss.visibility === 'hidden'
                    ) {
                        continue;
                    }
                    // Ignore transparent sidebar scrim behind drawer edges.
                    if (topEl.matches('[data-testid="sidebar-scrim"]')) {
                        continue;
                    }
                    occludedPoints += 1;
                    if (!occluderHint) occluderHint = selectorHintOf(topEl);
                    break;
                }
            }
            if (occludedPoints >= 2) {
                issues.push(`occluded by ${occluderHint} (${occludedPoints}/5 sample points)`);
            }
        }

        if (issues.length) {
            const hint = selectorHintOf(popup);
            const rawLabel = popup.getAttribute('aria-label') || popup.textContent;
            const textSample = norm(rawLabel).slice(0, 60);
            pushFinding({
                kind: 'clipped-popup',
                surface: '',
                viewport: '',
                signature: signatureOf('clipped-popup', popup, textSample),
                detail: issues.join('; '),
                selector_hint: hint,
                text_sample: textSample,
                rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
                usable_width: rect.width,
                font_size: parseFloat(css.fontSize) || null,
                scroll_width: popup.scrollWidth,
                client_width: popup.clientWidth,
                scroll_height: popup.scrollHeight,
                client_height: popup.clientHeight,
                has_title: Boolean(popup.getAttribute('title')),
                has_tooltip: false,
                in_popup: true,
            });
        }
    };

    for (const popup of openPopups) {
        inspectPopup(popup);
    }

    // 2. Helper to check squeezed inputs & blind truncation inside a root container.
    const scanContainer = (container, inPopup) => {
        // 2a. Squeezed inputs & selects
        const inputSelector = [
            'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="color"]):not([type="file"]):not([type="submit"]):not([type="button"]):not([type="reset"])',
            'textarea',
            'select',
            '[role="combobox"]',
            '[role="textbox"]',
            '[role="searchbox"]',
            '[role="spinbutton"]',
            '[data-slot="select-trigger"]',
        ].join(',');

        for (const el of container.querySelectorAll(inputSelector)) {
            if (!isVisible(el)) continue;
            if (!inPopup && openPopups.some((p) => p.contains(el))) continue;
            // Avoid double counting if combobox wraps <input> or CodeMirror wraps .cm-content.
            if (
                el.localName !== 'input'
                && el.matches('[role="combobox"]')
                && el.querySelector('input')
            ) {
                continue;
            }
            if (el.matches('.cm-content') && el.closest('.cm-editor')) continue;

            const rect = el.getBoundingClientRect();
            const css = styleOf(el);
            const fontSize = parseFloat(css.fontSize) || 14;
            const padX = (parseFloat(css.paddingLeft) || 0)
                + (parseFloat(css.paddingRight) || 0)
                + (parseFloat(css.borderLeftWidth) || 0)
                + (parseFloat(css.borderRightWidth) || 0);
            let chevron = 0;
            if (el.localName === 'select') {
                chevron = 20;
            } else if (el.matches('[data-slot="select-trigger"]')) {
                const svg = el.querySelector('svg');
                if (svg) chevron = svg.getBoundingClientRect().width + 4;
            }
            const usableW = Math.max(0, rect.width - padX - chevron);
            const maxLen = typeof el.maxLength === 'number' ? el.maxLength : -1;
            const isSelect = (
                el.localName === 'select' || el.matches('[data-slot="select-trigger"]')
            );
            const isNumeric = (
                el.type === 'number'
                || el.inputMode === 'numeric'
                || el.getAttribute('role') === 'spinbutton'
                || (maxLen > 0 && maxLen <= 4)
            );
            const isShortHex = maxLen > 4 && maxLen <= 8;

            const reasons = [];
            if (rect.width <= 2 || rect.height < (el.localName === 'textarea' ? 16 : 15)) {
                reasons.push(
                    `collapsed field (${Math.round(rect.width)}x${Math.round(rect.height)}px)`
                );
            } else if (isNumeric) {
                const reqW = Math.max(minShortNumericPx, fontSize * 1.8);
                if (rect.width < 30 || usableW < reqW) {
                    const uw = Math.round(usableW);
                    const rq = Math.round(reqW);
                    reasons.push(`numeric field too narrow (usable ${uw}px < ${rq}px)`);
                }
            } else if (isShortHex) {
                const reqW = Math.max(minHexInputPx, fontSize * 3.8);
                if (usableW < reqW) {
                    const uw = Math.round(usableW);
                    reasons.push(
                        `short code field too narrow (usable ${uw}px < ${Math.round(reqW)}px)`
                    );
                }
            } else if (isSelect) {
                const valueSlot = el.querySelector('[data-slot="select-value"]');
                const minClipH = Math.max(tolerance, fontSize * 0.35);
                const valueClip = valueSlot
                    ? (valueSlot.scrollWidth > valueSlot.clientWidth + tolerance
                        || valueSlot.scrollHeight > valueSlot.clientHeight + minClipH)
                    : false;
                let selfClip = el.scrollWidth > el.clientWidth + tolerance || valueClip;
                if (
                    el.localName === 'select'
                    && el.selectedOptions
                    && el.selectedOptions.length > 0
                ) {
                    const selText = norm(el.selectedOptions[0].textContent);
                    if (selText) {
                        if (!scanContainer._ctx) {
                            scanContainer._ctx = document.createElement('canvas').getContext('2d');
                        }
                        const ctx = scanContainer._ctx;
                        if (ctx) {
                            const fAlt = `${css.fontWeight} ${css.fontSize} ${css.fontFamily}`;
                            ctx.font = css.font || fAlt;
                            if (ctx.measureText(selText).width > usableW + tolerance) {
                                selfClip = true;
                            }
                        }
                    }
                }
                if (usableW < 18 || (usableW < 36 && selfClip)) {
                    reasons.push(`select too narrow (usable ${Math.round(usableW)}px < 36px)`);
                } else if (usableW < minSelectUsablePx && selfClip) {
                    const uw = Math.round(usableW);
                    reasons.push(
                        `select too narrow and clipped (usable ${uw}px < ${minSelectUsablePx}px)`
                    );
                } else if (
                    selfClip
                    && usableW < 120
                    && !hasTitleReveal(el, el.textContent, container)
                ) {
                    const uw = Math.round(usableW);
                    reasons.push(
                        `select value clipped at ${uw}px (${el.scrollWidth} > ${el.clientWidth}px)`
                    );
                }
            } else {
                const reqW = Math.max(minInputUsablePx, fontSize * minInputFontMultiple);
                if (usableW < reqW) {
                    const uw = Math.round(usableW);
                    const rw = Math.round(reqW);
                    const bw = Math.round(rect.width);
                    reasons.push(
                        `input too narrow to read/type (usable ${uw}px < ${rw}px, box ${bw}px)`
                    );
                } else if (
                    el.value
                    && el.scrollWidth > el.clientWidth + tolerance
                    && usableW < 110
                ) {
                    const uw = Math.round(usableW);
                    reasons.push(
                        `populated input overflow-clipped at ${uw}px `
                        + `(${el.scrollWidth} > ${el.clientWidth}px)`
                    );
                }
            }

            for (const anc of clipAncestors(el, container)) {
                if (anc.sx) break;
                if (
                    anc.cx
                    && (rect.left < anc.left - tolerance || rect.right > anc.right + tolerance)
                ) {
                    reasons.push(`field clipped horizontally by ${selectorHintOf(anc.el)}`);
                    break;
                }
            }

            if (reasons.length) {
                const rawVal = (
                    el.value
                    || el.textContent
                    || el.getAttribute('placeholder')
                    || el.getAttribute('aria-label')
                );
                const val = norm(rawVal).slice(0, 48);
                const rawLabelHint = (
                    el.getAttribute('aria-label')
                    || el.getAttribute('placeholder')
                    || el.getAttribute('name')
                    || val
                );
                const labelHint = norm(rawLabelHint);
                pushFinding({
                    kind: 'squeezed-input',
                    surface: '',
                    viewport: '',
                    signature: signatureOf('squeezed-input', el, labelHint),
                    detail: reasons.join('; '),
                    selector_hint: selectorHintOf(el),
                    text_sample: val,
                    rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
                    usable_width: Math.round(usableW * 10) / 10,
                    font_size: Math.round(fontSize * 10) / 10,
                    scroll_width: el.scrollWidth,
                    client_width: el.clientWidth,
                    scroll_height: el.scrollHeight,
                    client_height: el.clientHeight,
                    has_title: Boolean(el.getAttribute('title')),
                    has_tooltip: hasInteractiveReveal(el, container),
                    in_popup: inPopup,
                });
            }
        }

        // 2b. Blind truncation
        const rawHits = [];
        const textRange = document.createRange();
        const skipTags = new Set([
            'SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'TEXTAREA', 'INPUT', 'SELECT', 'OPTION',
        ]);
        for (const el of container.querySelectorAll('*')) {
            if (skipTags.has(el.tagName) || el.closest('svg')) continue;
            if (!inPopup && openPopups.some((p) => p.contains(el))) continue;
            if (!isVisible(el)) continue;
            // Only examine elements that hold direct text or explicit truncation CSS.
            const css = styleOf(el);
            const hasDirectText = Array.from(el.childNodes).some(
                (n) => n.nodeType === Node.TEXT_NODE && norm(n.textContent).length > 0
            );
            const noWrapClip = (
                (css.overflowX === 'hidden' || css.overflowX === 'clip')
                && css.whiteSpace === 'nowrap'
            );
            const explicitTrunc = (
                css.textOverflow.includes('ellipsis')
                || Number(css.webkitLineClamp) > 0
                || noWrapClip
            );
            if (!hasDirectText && !explicitTrunc) continue;

            const textVal = norm(el.textContent);
            if (!textVal) continue;
            if (
                el.closest('button, [role="button"]')
                && el.getAttribute('aria-hidden') === 'true'
            ) {
                continue;
            }

            const clipX = (css.overflowX === 'hidden' || css.overflowX === 'clip')
                && el.clientWidth > 0
                && el.scrollWidth > el.clientWidth + tolerance;
            const clampFont = Math.max(tolerance, (parseFloat(css.fontSize) || 14) * 0.35);
            const clipY = (
                css.overflowY === 'hidden'
                || css.overflowY === 'clip'
                || Number(css.webkitLineClamp) > 0
            ) && el.clientHeight > 0 && el.scrollHeight > el.clientHeight + clampFont;

            let ancClip = '';
            if (!clipX && !clipY && hasDirectText && !isInHorizontalScroller(el, container)) {
                for (const child of el.childNodes) {
                    if (child.nodeType !== Node.TEXT_NODE || !norm(child.textContent)) continue;
                    textRange.selectNodeContents(child);
                    for (const tRect of textRange.getClientRects()) {
                        if (tRect.width <= 0 || tRect.height <= 0) continue;
                        let stopX = false;
                        let stopY = false;
                        for (const anc of clipAncestors(el, container)) {
                            if (anc.sx) stopX = true;
                            if (anc.sy) stopY = true;
                            if (stopX && stopY) break; // Scrollable axes revealed.
                            const ancCss = styleOf(anc.el);
                            const wrappedOffLine = !stopY
                                && anc.cy
                                && ancCss.display.includes('flex')
                                && ancCss.flexWrap === 'wrap'
                                && tRect.top >= anc.bottom - 4;
                            if (wrappedOffLine) {
                                stopY = true;
                                if (stopX) break;
                            }
                            const cutX = !stopX && anc.cx && (
                                tRect.left < anc.left - tolerance
                                || tRect.right > anc.right + tolerance
                            );
                            const cutY = !stopY && anc.cy && (
                                tRect.top < anc.top - tolerance
                                || tRect.bottom > anc.bottom + tolerance
                            );
                            if (cutX || cutY) {
                                ancClip = `clipped by ${selectorHintOf(anc.el)}`;
                                break;
                            }
                        }
                        if (ancClip) break;
                    }
                    if (ancClip) break;
                }
            }

            if (!clipX && !clipY && !ancClip) continue;

            const titleOk = hasTitleReveal(el, textVal, container);
            const tipOk = hasInteractiveReveal(el, container);
            if (titleOk || tipOk) continue;

            rawHits.push({el, textVal, clipX, clipY, ancClip, css});
        }

        // Deduplicate nested truncation hits: prefer the innermost truncated element.
        const hitSet = new Set(rawHits.map((h) => h.el));
        for (const hit of rawHits) {
            const hasTruncChild = Array.from(hitSet).some(
                (other) => other !== hit.el && hit.el.contains(other)
            );
            if (hasTruncChild) continue;
            const rect = hit.el.getBoundingClientRect();
            const parts = [];
            if (hit.clipX) {
                parts.push(
                    `horizontal truncate (${hit.el.scrollWidth} > ${hit.el.clientWidth}px)`
                );
            }
            if (hit.clipY) {
                parts.push(
                    `vertical clamp/clip (${hit.el.scrollHeight} > ${hit.el.clientHeight}px)`
                );
            }
            if (hit.ancClip) parts.push(hit.ancClip);
            parts.push('no title/tooltip/reveal');
            pushFinding({
                kind: 'blind-truncation',
                surface: '',
                viewport: '',
                signature: signatureOf('blind-truncation', hit.el, hit.textVal),
                detail: parts.join('; '),
                selector_hint: selectorHintOf(hit.el),
                text_sample: hit.textVal.slice(0, 80),
                rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
                usable_width: rect.width,
                font_size: parseFloat(hit.css.fontSize) || null,
                scroll_width: hit.el.scrollWidth,
                client_width: hit.el.clientWidth,
                scroll_height: hit.el.scrollHeight,
                client_height: hit.el.clientHeight,
                has_title: false,
                has_tooltip: false,
                in_popup: inPopup,
            });
        }

        // 2c. Native <select> selected option truncation without title/tooltip
        for (const sel of container.querySelectorAll('select')) {
            if (!isVisible(sel)) continue;
            if (!inPopup && openPopups.some((p) => p.contains(sel))) continue;
            if (!sel.selectedOptions || sel.selectedOptions.length === 0) continue;
            const selText = norm(sel.selectedOptions[0].textContent);
            if (!selText) continue;
            const rect = sel.getBoundingClientRect();
            const css = styleOf(sel);
            const padX = (parseFloat(css.paddingLeft) || 0)
                + (parseFloat(css.paddingRight) || 0)
                + (parseFloat(css.borderLeftWidth) || 0)
                + (parseFloat(css.borderRightWidth) || 0);
            const usableW = Math.max(0, rect.width - padX - 20);
            if (usableW < 36) continue; // Already caught as squeezed-input.
            if (!scanContainer._ctx) {
                scanContainer._ctx = document.createElement('canvas').getContext('2d');
            }
            const ctx = scanContainer._ctx;
            if (!ctx) continue;
            ctx.font = css.font || `${css.fontWeight} ${css.fontSize} ${css.fontFamily}`;
            const textW = ctx.measureText(selText).width;
            if (
                textW > usableW + tolerance
                && !hasTitleReveal(sel, selText, container)
                && !hasInteractiveReveal(sel, container)
            ) {
                const tw = Math.round(textW);
                const uw = Math.round(usableW);
                pushFinding({
                    kind: 'blind-truncation',
                    surface: '',
                    viewport: '',
                    signature: signatureOf('blind-truncation', sel, selText),
                    detail: (
                        `native select text clipped (${tw} > ${uw}px); `
                        + 'no title/tooltip/reveal'
                    ),
                    selector_hint: selectorHintOf(sel),
                    text_sample: selText.slice(0, 80),
                    rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
                    usable_width: Math.round(usableW * 10) / 10,
                    font_size: parseFloat(css.fontSize) || null,
                    scroll_width: Math.round(textW),
                    client_width: Math.round(usableW),
                    scroll_height: Math.round(rect.height),
                    client_height: Math.round(rect.height),
                    has_title: false,
                    has_tooltip: false,
                    in_popup: inPopup,
                });
            }
        }

        // 2d. Inline cards > ~40% of viewport height with no inner scroll
        if (!inPopup) {
            const limitPx = Math.max(240, window.innerHeight * maxCardViewportRatio);
            const cardSelector = [
                '[data-testid="approval-card"]',
                '[data-testid="annotation-card"]',
                '[data-testid="routing-decision-card"]',
                '[data-testid="smart-routing-card"]',
                '[data-testid="terminal-command-card"]',
                '[data-testid="slash-command-card"]',
                '[data-testid="pull-request-reference-card"]',
                '[data-testid="tasks-progress-card"]',
                '[data-testid="sandbox-resume-notice"]',
                '[data-testid="approval-timeout-notice"]',
                '[data-testid="stream-interruption-notice"]',
                '[data-testid="tool-value-view"]',
                '[data-testid="tool-prose-value"]',
                '[data-testid="tool-error-box"]',
                '[data-testid="exit-plan-mode-review"]',
                '[data-slot="alert"]',
            ].join(',');
            const seenCards = new Set();
            const cardCandidates = [];
            if (
                container !== document.body
                && container.matches
                && container.matches(cardSelector)
            ) {
                cardCandidates.push(container);
            }
            cardCandidates.push(...container.querySelectorAll(cardSelector));
            for (const card of cardCandidates) {
                if (seenCards.has(card)) continue;
                seenCards.add(card);
                if (!isVisible(card)) continue;
                if (openPopups.some((p) => p === card || p.contains(card))) continue;
                // Keep outermost matched card so nested alerts do not double-report.
                const outerCard = card.parentElement?.closest(cardSelector);
                if (
                    outerCard
                    && isVisible(outerCard)
                    && !openPopups.some((p) => p.contains(outerCard))
                ) {
                    continue;
                }
                const rect = card.getBoundingClientRect();
                if (rect.height <= limitPx) continue;
                const css = styleOf(card);
                const selfScrolls =
                    (css.overflowY === 'auto' || css.overflowY === 'scroll')
                    && card.scrollHeight > card.clientHeight + tolerance
                    && card.clientHeight > 0;
                if (selfScrolls) continue;

                const scrollKids = Array.from(card.querySelectorAll('*')).filter((el) => {
                    const c = styleOf(el);
                    return (
                        (c.overflowY === 'auto' || c.overflowY === 'scroll')
                        && el.scrollHeight > el.clientHeight + tolerance
                        && el.clientHeight > 0
                    );
                });
                let boundedByScrollChild = false;
                if (scrollKids.length > 0) {
                    const uncappedBlock = Array.from(card.querySelectorAll('*')).some((el) => {
                        if (!isVisible(el)) return false;
                        if (scrollKids.some((s) => s === el || s.contains(el) || el.contains(s))) {
                            return false;
                        }
                        return el.getBoundingClientRect().height > limitPx * 0.85;
                    });
                    boundedByScrollChild = !uncappedBlock;
                }
                if (boundedByScrollChild) continue;

                const hint = selectorHintOf(card);
                const rawSample = norm(card.textContent).slice(0, 60);
                const pct = Math.round((rect.height / Math.max(1, window.innerHeight)) * 100);
                const ch = Math.round(rect.height);
                const vh = window.innerHeight;
                const lim = Math.round(limitPx);
                pushFinding({
                    kind: 'unbounded-card',
                    surface: '',
                    viewport: '',
                    signature: signatureOf('unbounded-card', card, rawSample),
                    detail: (
                        `card height ${ch}px (${pct}% of ${vh}px viewport) `
                        + `exceeds limit ${lim}px without inner scroll`
                    ),
                    selector_hint: hint,
                    text_sample: rawSample,
                    rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
                    usable_width: Math.round(rect.width),
                    font_size: parseFloat(css.fontSize) || null,
                    scroll_width: card.scrollWidth,
                    client_width: card.clientWidth,
                    scroll_height: card.scrollHeight,
                    client_height: card.clientHeight,
                    has_title: false,
                    has_tooltip: false,
                    in_popup: false,
                });
            }
        }
    };

    scanContainer(rootScope, false);
    for (const popup of openPopups) {
        scanContainer(popup, true);
    }

    return {
        findings,
        scope_missing: false,
        viewport: {width: window.innerWidth, height: window.innerHeight},
    };
}"""


def probe_ui_fit(
    page: Page,
    *,
    surface: str,
    viewport_label: str,
    scope: Locator | str | None = None,
    tolerance: float = 2.0,
    min_input_usable_px: float = 72.0,
    min_input_font_multiple: float = 5.0,
    min_short_numeric_px: float = 24.0,
    min_hex_input_px: float = 54.0,
    min_select_usable_px: float = 72.0,
    max_card_viewport_ratio: float = 0.40,
) -> list[UiFitFinding]:
    """Run the 4-defect UI fit probe on ``scope`` plus any open portaled popups."""
    err_boundary = page.get_by_text("Unable to display this page.").first
    if err_boundary.count() > 0 and err_boundary.is_visible():
        raise AssertionError(
            f"[{surface} @ {viewport_label}] Page hit RenderErrorBoundary "
            "('Unable to display this page.'); fix fixture or UI crash before auditing layout."
        )

    scope_selector: str | None
    if scope is None:
        scope_selector = None
    elif isinstance(scope, str):
        scope_selector = scope
    else:
        raw = scope.evaluate(
            """el => {
                if (!el.id) el.dataset.uiFitProbeScope = '1';
                return el.id ? '#' + CSS.escape(el.id) : '[data-ui-fit-probe-scope="1"]';
            }"""
        )
        scope_selector = str(raw)

    try:
        raw_result: dict[str, Any] = page.evaluate(
            _PROBE_JS,
            {
                "scopeSelector": scope_selector,
                "tolerance": tolerance,
                "minInputUsablePx": min_input_usable_px,
                "minInputFontMultiple": min_input_font_multiple,
                "minShortNumericPx": min_short_numeric_px,
                "minHexInputPx": min_hex_input_px,
                "minSelectUsablePx": min_select_usable_px,
                "maxCardViewportRatio": max_card_viewport_ratio,
            },
        )
    finally:
        if isinstance(scope, Locator):
            with contextlib.suppress(PlaywrightError):
                scope.evaluate("el => el.removeAttribute('data-ui-fit-probe-scope')")

    assert not raw_result.get("scope_missing"), (
        f"{surface} ({viewport_label}): probe scope missing"
    )
    findings: list[UiFitFinding] = []
    for item in raw_result.get("findings", []):
        findings.append(
            UiFitFinding(
                kind=item["kind"],
                surface=surface,
                viewport=viewport_label,
                signature=item["signature"],
                detail=item["detail"],
                selector_hint=item["selector_hint"],
                text_sample=item.get("text_sample", ""),
                rect=item.get("rect"),
                usable_width=item.get("usable_width"),
                font_size=item.get("font_size"),
                scroll_width=item.get("scroll_width"),
                client_width=item.get("client_width"),
                scroll_height=item.get("scroll_height"),
                client_height=item.get("client_height"),
                has_title=bool(item.get("has_title", False)),
                has_tooltip=bool(item.get("has_tooltip", False)),
                in_popup=bool(item.get("in_popup", False)),
            )
        )
    return findings


def record_findings_json(
    findings: list[UiFitFinding],
    *,
    surface: str,
    viewport_label: str,
    output_dir: Path,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Persist structured probe results under the Playwright output directory."""
    records_dir = output_dir / "ui-fit-records"
    records_dir.mkdir(parents=True, exist_ok=True)
    path = records_dir / f"{surface}__{viewport_label}.json"
    payload = {
        "surface": surface,
        "viewport": viewport_label,
        "count": len(findings),
        "findings": [f.to_dict() for f in findings],
        "extra": extra or {},
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def assert_ui_fit_contract(
    findings: list[UiFitFinding],
    *,
    surface: str,
    viewport_label: str,
    known_debt: dict[FindingKey, str],
    output_dir: Path,
    extra: dict[str, Any] | None = None,
) -> None:
    """Assert zero unexpected regressions and zero stale debt entries (ratchet)."""
    record_path = record_findings_json(
        findings,
        surface=surface,
        viewport_label=viewport_label,
        output_dir=output_dir,
        extra=extra,
    )
    actual_by_key = {f.key(): f for f in findings}
    expected_keys = {key for key in known_debt if key[0] == surface and key[1] == viewport_label}
    unexpected = sorted(set(actual_by_key) - expected_keys)
    stale = sorted(expected_keys - set(actual_by_key))
    if not unexpected and not stale:
        return

    lines = [f"UI fit contract mismatch for {surface} @ {viewport_label} (record: {record_path})"]
    if unexpected:
        lines.append(f"Unexpected findings ({len(unexpected)}):")
        for key in unexpected:
            item = actual_by_key[key]
            lines.append(
                f"  + {key!r} :: {item.detail} "
                f"| hint={item.selector_hint} | sample={item.text_sample!r}"
            )
    if stale:
        lines.append(
            f"Stale known-debt entries ({len(stale)} — fixed! remove from KNOWN_UI_FIT_DEBT):"
        )
        for key in stale:
            lines.append(f"  - {key!r} ({known_debt[key]})")
    raise AssertionError("\n".join(lines))
