// In-frame comment bridge for the HTML artifact preview: the server inlines
// these bytes and htmlCommentBridge.ts imports them ?raw. Dependency-free; it
// runs in the artifact's opaque-origin frame and no-ops without a nonce.

(function () {
  var script = document.currentScript;
  var NONCE = (document.currentScript && document.currentScript.dataset.omniNonce) || "";
  if (!NONCE) return;

  var panelBase =
    location.protocol === "about:" && document.querySelector("base[data-omni-artifact][href]");
  var documentUrl = panelBase ? new URL(panelBase.href) : location;

  var SRC = "omni-html-comment";
  var T = {
    init: "omni:init",
    ready: "omni:ready",
    setComments: "omni:setComments",
    setActive: "omni:setActive",
    setAddCommentShortcut: "omni:setAddCommentShortcut",
    selection: "omni:selection",
    commentClick: "omni:commentClick",
    selectionCleared: "omni:selectionCleared",
    openPath: "omni:openPath",
    orphans: "omni:orphans",
    zoom: "omni:zoom",
    scroll: "omni:scroll",
    restoreScroll: "omni:restoreScroll",
  };

  // The highlight styles live here rather than in the injected markup so the
  // server only has to inject scripts.
  var style = document.createElement("style");
  style.textContent =
    "::highlight(omni-comment){background-color:rgba(250,204,21,0.25);}" +
    "::highlight(omni-comment-active){background-color:rgba(250,204,21,0.5);}";
  (document.head || document.documentElement).appendChild(style);

  var port = null;
  // The visitor shell's init marks visit mode: link clicks must keep the shell
  // in place, unlike the panel's own link routing.
  var VISIT = false;
  var comments = [];
  var addCommentBindings = [];
  var shortcutRevision = 0;
  var active = null;
  var activeSynced = false;
  var activeRanges = []; // ranges matching the active comment (for scroll-into-view)
  var ranges = []; // [{ id, range }] for click hit-testing

  function send(msg) {
    if (!port) return;
    msg.source = SRC;
    msg.nonce = NONCE;
    try {
      port.postMessage(msg);
    } catch {
      // The parent may have closed the port between messages; dropping is safe.
    }
  }

  function blockOwner(node) {
    var el = node.parentElement;
    while (el && el !== document.body) {
      if (
        /^(P|DIV|SECTION|ARTICLE|HEADER|FOOTER|MAIN|ASIDE|LI|PRE|BLOCKQUOTE|H[1-6]|TD|TH|TR)$/i.test(
          el.tagName,
        )
      )
        return el;
      el = el.parentElement;
    }
    return document.body;
  }

  function blockGap(previous, next) {
    var a = blockOwner(previous);
    var b = blockOwner(next);
    if (a === b) return "";
    return a.tagName === "P" || b.tagName === "P" ? "\n\n" : "\n";
  }

  // Flat rendered-text index. A block gap is indexed as text so a selection
  // across paragraphs matches the quote sent to the parent.
  function buildIndex(includeBreaks) {
    var walker = document.createTreeWalker(
      document.body,
      NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
      {
        acceptNode: function (n) {
          if (n.nodeType === 1 && n.tagName !== "BR") return NodeFilter.FILTER_SKIP;
          var p = n.nodeType === 1 ? n : n.parentElement;
          if (!p) return NodeFilter.FILTER_REJECT;
          var tag = p.tagName;
          if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT") {
            return NodeFilter.FILTER_REJECT;
          }
          var visibility = window.getComputedStyle(p).visibility;
          if (visibility === "hidden" || visibility === "collapse") return NodeFilter.FILTER_REJECT;
          for (var el = p; el; el = el.parentElement) {
            if (window.getComputedStyle(el).display === "none") return NodeFilter.FILTER_REJECT;
          }
          return NodeFilter.FILTER_ACCEPT;
        },
      },
    );
    var nodes = [];
    var text = "";
    var n;
    while ((n = walker.nextNode())) {
      // Native selections include BR line breaks even within a single cell.
      if (n.nodeType === 1) {
        if (includeBreaks !== false) text += "\n";
        continue;
      }
      if (nodes.length) text += blockGap(nodes[nodes.length - 1].node, n);
      nodes.push({ node: n, start: text.length });
      text += n.nodeValue;
    }
    return { nodes: nodes, text: text };
  }

  function locate(nodes, pos, preferNext) {
    for (var i = 0; i < nodes.length; i++) {
      if (pos < nodes[i].start) return { node: nodes[i].node, offset: 0 };
      var len = nodes[i].node.nodeValue.length;
      if (pos < nodes[i].start + len || (!preferNext && pos === nodes[i].start + len)) {
        return { node: nodes[i].node, offset: pos - nodes[i].start };
      }
    }
    var last = nodes[nodes.length - 1];
    return last ? { node: last.node, offset: last.node.nodeValue.length } : null;
  }

  function contextBefore(text, end) {
    var start = Math.max(0, end - 32);
    if (
      start > 0 &&
      /[\uDC00-\uDFFF]/.test(text.charAt(start)) &&
      /[\uD800-\uDBFF]/.test(text.charAt(start - 1))
    )
      start++;
    return text.slice(start, end);
  }

  function contextAfter(text, start) {
    var end = Math.min(text.length, start + 32);
    if (
      end < text.length &&
      /[\uD800-\uDBFF]/.test(text.charAt(end - 1)) &&
      /[\uDC00-\uDFFF]/.test(text.charAt(end))
    )
      end--;
    return text.slice(start, end);
  }

  // Whitespace-normalized view of a string: runs of whitespace collapse to a
  // single space, with a map from each normalized index back to its raw offset
  // (plus a trailing sentinel = raw length). charAt(i) <= " " treats every code
  // point <= U+0020 (space, tab, CR/LF, FF) as whitespace without needing regex.
  function normWs(text) {
    var norm = "";
    var map = [];
    var prevSpace = false;
    for (var i = 0; i < text.length; i++) {
      var ch = text.charAt(i);
      if (ch <= " ") {
        if (prevSpace) continue;
        norm += " ";
        map.push(i);
        prevSpace = true;
      } else {
        norm += ch;
        map.push(i);
        prevSpace = false;
      }
    }
    map.push(text.length);
    return { norm: norm, map: map };
  }

  // All ranges matching the anchor. anchor_content is rendered-selection text
  // (whitespace collapsed) but the haystack is raw text-node data that preserves
  // the source's newlines/indentation, so match on the normalized view and map
  // normalized offsets back to raw node positions. H (the normalized view of
  // index.text) is passed in so repaint builds it once for all comments.
  function anchorRanges(index, H, anchor, overlapping) {
    var out = [];
    var raw = (anchor || "").trim();
    if (!raw) return out;
    var needle = normWs(raw).norm.trim();
    if (!needle) return out;
    var from = 0;
    var guard = 0;
    while (guard++ < 1000) {
      var at = H.norm.indexOf(needle, from);
      if (at === -1) break;
      var s = locate(index.nodes, H.map[at], true);
      var e = locate(index.nodes, H.map[at + needle.length]);
      if (s && e) {
        var r = document.createRange();
        try {
          r.setStart(s.node, s.offset);
          r.setEnd(e.node, e.offset);
          out.push(r);
        } catch {
          // A boundary that no longer resolves to a valid range is skipped.
        }
      }
      from = at + (overlapping ? 1 : Math.max(1, needle.length));
    }
    return out;
  }

  function selectorFor(node) {
    var el = node.nodeType === 1 ? node : node.parentElement;
    var parts = [];
    while (el && el !== document.body && parts.length < 20) {
      if (el.id && typeof CSS !== "undefined" && CSS.escape) {
        var id = "#" + CSS.escape(el.id);
        if (document.querySelectorAll(id).length === 1) {
          parts.unshift(id);
          break;
        }
      }
      var ordinal = 1;
      for (var prev = el.previousElementSibling; prev; prev = prev.previousElementSibling) {
        if (prev.tagName === el.tagName) ordinal++;
      }
      parts.unshift(el.tagName.toLowerCase() + ":nth-of-type(" + ordinal + ")");
      el = el.parentElement;
    }
    if (el === document.body) parts.unshift("body");
    else if (el && parts.length >= 20) return undefined;
    var selector = parts.join(" > ");
    if (!selector || selector.length > 700) return undefined;
    try {
      var matches = document.querySelectorAll(selector);
      return matches.length === 1 ? selector : undefined;
    } catch {
      return undefined;
    }
  }

  function matchingRanges(index, H, anchor) {
    if (!anchor || typeof anchor.text !== "string" || !anchor.text.trim()) return [];
    var needle = normWs(anchor.text.trim()).norm.trim();
    var prefix = normWs(anchor.prefix || "").norm;
    var suffix = normWs(anchor.suffix || "").norm;
    var match = -1;
    var from = 0;
    while (from <= H.norm.length) {
      var at = H.norm.indexOf(needle, from);
      if (at < 0) break;
      var end = at + needle.length;
      if (
        H.norm.slice(Math.max(0, at - prefix.length), at) === prefix &&
        H.norm.slice(end, end + suffix.length) === suffix
      ) {
        if (match !== -1) return null;
        match = at;
      }
      from = at + 1;
    }
    if (match === -1) return [];
    var s = locate(index.nodes, H.map[match], true);
    var e = locate(index.nodes, H.map[match + needle.length]);
    if (!s || !e) return [];
    var range = document.createRange();
    try {
      range.setStart(s.node, s.offset);
      range.setEnd(e.node, e.offset);
    } catch {
      return [];
    }
    return [range];
  }

  // Flat raw-text offset of a selection boundary (node, offset) within the
  // index's concatenated text. When the boundary is a text node we map directly;
  // when it's an element (e.g. selecting a whole <span>, the boundary is the
  // parent with a child index) we return the flat start of the first indexed
  // text node at or after that boundary, using a collapsed range to compare
  // document order. Returns -1 if nothing matches.
  function flatOffset(index, node, offset) {
    if (node.nodeType === 3) {
      for (var i = 0; i < index.nodes.length; i++) {
        if (index.nodes[i].node === node) return index.nodes[i].start + offset;
      }
      return -1;
    }
    var boundary = document.createRange();
    try {
      boundary.setStart(node, offset);
    } catch {
      return -1;
    }
    for (var k = 0; k < index.nodes.length; k++) {
      var tn = index.nodes[k].node;
      // First text node that starts at or after the boundary.
      if (boundary.comparePoint(tn, 0) >= 0) return index.nodes[k].start;
    }
    return index.text.length;
  }

  // Which occurrence (0-based, document order) of the selected text the current
  // selection is, so the parent can anchor to the copy actually selected rather
  // than the first text match. Counts normalized matches starting before the
  // selection's start — mirrors anchorRanges/anchorOccurrence so a wrapped
  // occurrence still counts. Returns 0 if the position can't be resolved.
  function selectionAnchor(range, text) {
    var index = buildIndex();
    var start = flatOffset(index, range.startContainer, range.startOffset);
    var end = flatOffset(index, range.endContainer, range.endOffset);
    if (start < 0 || end <= start) return null;
    var H = normWs(index.text);
    var needle = normWs((text || "").trim()).norm.trim();
    if (!needle) return null;
    // Native selection is authoritative. If our rendered index cannot account
    // for its text, keep the selection unresolved rather than invent an excerpt.
    if (normWs(index.text.slice(start, end)).norm.trim() !== needle) return null;
    var count = 0;
    var from = 0;
    while (from <= H.norm.length) {
      var at = H.norm.indexOf(needle, from);
      if (at === -1) break;
      if (H.map[at] >= start) {
        return {
          occ: count,
          text: text,
          prefix: contextBefore(H.norm, at),
          suffix: contextAfter(H.norm, at + needle.length),
          selector: selectorFor(range.commonAncestorContainer),
        };
      }
      count++;
      from = at + 1;
    }
    return null;
  }

  function repaint() {
    var supported =
      typeof CSS !== "undefined" && CSS.highlights && typeof Highlight !== "undefined";
    var index = buildIndex();
    // Normalize the document text once and reuse it for every comment, rather
    // than rebuilding the whitespace map per comment inside anchorRanges.
    var H = normWs(index.text);
    // Saved anchors predate BR-aware text. Both views must identify one range.
    var legacyIndex = buildIndex(false);
    var legacyH = normWs(legacyIndex.text);
    ranges = [];
    var base = [];
    var activeHi = [];
    var orphans = [];
    for (var i = 0; i < comments.length; i++) {
      var c = comments[i];
      var picked = c.anchor
        ? matchingRanges(index, H, c.anchor)
        : typeof c.occ === "number" && c.occ >= 0
          ? anchorRanges(legacyIndex, legacyH, c.anchor_content).slice(c.occ, c.occ + 1)
          : [];
      if (c.anchor && legacyH.norm !== H.norm) {
        var legacy = matchingRanges(legacyIndex, legacyH, c.anchor);
        if (picked === null || legacy === null) picked = [];
        else if (!picked.length) picked = legacy;
        else if (
          legacy.length &&
          (picked[0].compareBoundaryPoints(Range.START_TO_START, legacy[0]) !== 0 ||
            picked[0].compareBoundaryPoints(Range.END_TO_END, legacy[0]) !== 0)
        )
          picked = [];
      }
      picked = picked || [];
      if (!picked.length && c.id) orphans.push(c.id);
      var isActive = active && active.comment_id === c.id;
      for (var j = 0; j < picked.length; j++) {
        ranges.push({ id: c.id, range: picked[j] });
        if (isActive) activeHi.push(picked[j]);
        else base.push(picked[j]);
      }
    }
    activeRanges = activeHi;
    send({ type: T.orphans, ids: orphans });
    if (!supported) return;
    try {
      CSS.highlights.set("omni-comment", new Highlight(...base.filter(Boolean)));
      CSS.highlights.set("omni-comment-active", new Highlight(...activeHi.filter(Boolean)));
    } catch {
      // Custom Highlight support can be partial; losing paint is non-fatal.
    }
  }

  // Restore the saved offset after a remount, re-asserting it each frame because late content
  // can clamp it. Scroll input ends it early, as does any scroll the layout didn't cause, the
  // artifact's own included; a click doesn't. Reports stay off so clamps can't overwrite it.
  const USER_SCROLL_EVENTS = ["wheel", "touchmove", "keydown"];
  const SCROLL_KEYS = ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "];
  let scrollRestore = null; // { top, deadline, y, layout, anchoring, inputs } while restoring
  let scrollRestoreFrame = 0;
  let restoreHide = null; // the injected style hiding the page until the restore ends
  let spentRestoreTop = null; // where a spent budget left the page, until its scroll event arrives

  function revealPage() {
    if (restoreHide) restoreHide.remove();
    restoreHide = null;
  }

  // `report` saves the offset the page shows when the reader or a comment pick ends the
  // restore. A spent budget doesn't, so a page that loads slowly keeps the reader's offset.
  function settleScrollRestore(report) {
    revealPage();
    if (!scrollRestore) return;
    const anchoring = scrollRestore.anchoring;
    scrollRestore = null;
    cancelAnimationFrame(scrollRestoreFrame);
    document.documentElement.style.setProperty(
      "overflow-anchor",
      anchoring.value,
      anchoring.priority,
    );
    for (let i = 0; i < USER_SCROLL_EVENTS.length; i++) {
      window.removeEventListener(USER_SCROLL_EVENTS[i], onRestoreInput, true);
    }
    if (report) onScroll();
    else spentRestoreTop = window.scrollY;
  }

  // Keys typed into a form field or editable text move its caret or value, not the page.
  function isEditableTarget(target) {
    return (
      !!target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))
    );
  }

  // Space presses a focused button or toggles a <summary> instead of scrolling.
  function spaceActivates(key, target) {
    return key === " " && !!target && /^(BUTTON|SUMMARY)$/.test(target.tagName);
  }

  // Capture runs before the page's own handlers, so the next frame judges whether they
  // consumed the input; a Ctrl+wheel or a multi-touch move is a pinch, not a scroll.
  function onRestoreInput(e) {
    // At `window`, a key pressed inside a web component's shadow root targets its host.
    const target = e.composedPath()[0] || e.target;
    const scrollKey =
      SCROLL_KEYS.indexOf(e.key) !== -1 &&
      !isEditableTarget(target) &&
      !spaceActivates(e.key, target);
    const pinch =
      (e.type === "wheel" && e.ctrlKey) ||
      (e.type === "touchmove" && !!e.touches && e.touches.length > 1);
    if (e.type === "keydown" ? scrollKey : !pinch) scrollRestore.inputs.push(e);
  }

  function inputScrolledDuringRestore() {
    return scrollRestore.inputs.some(function (e) {
      return !e.defaultPrevented;
    });
  }

  // The document and viewport sizes, which bound the offset the page can reach.
  function layoutSize() {
    return [document.documentElement.scrollHeight, window.innerWidth, window.innerHeight].join();
  }

  // Scrollbar drags fire no input events, so any move the layout didn't cause (the document
  // and viewport keep their sizes) ends the restore, a scroll by the artifact's script included.
  function readerMovedDuringRestore() {
    const moved = Math.abs(window.scrollY - scrollRestore.y) >= 1;
    return moved && layoutSize() === scrollRestore.layout;
  }

  function applyScrollRestore() {
    if (!scrollRestore) return;
    const readerMoved = readerMovedDuringRestore() || inputScrolledDuringRestore();
    // "instant" overrides an artifact's `scroll-behavior: smooth`. A frame throttled past the
    // deadline still re-asserts once, since the page may have grown in the meantime.
    if (!readerMoved) {
      window.scrollTo({ left: window.scrollX, top: scrollRestore.top, behavior: "instant" });
    }
    if (readerMoved || performance.now() >= scrollRestore.deadline) {
      settleScrollRestore(readerMoved);
      return;
    }
    scrollRestore.inputs = [];
    scrollRestore.y = window.scrollY;
    if (Math.abs(scrollRestore.y - scrollRestore.top) <= 1) revealPage();
    scrollRestore.layout = layoutSize();
    scrollRestoreFrame = requestAnimationFrame(applyScrollRestore);
  }

  function startScrollRestore(override) {
    const styles = document.querySelectorAll("style[data-omni-restore-hide]");
    for (let i = 0; i < styles.length; i++) {
      if (styles[i].getAttribute("data-omni-restore-hide") === NONCE) restoreHide = styles[i];
    }
    let saved = null;
    try {
      saved = override || JSON.parse(script.getAttribute("data-omni-restore-scroll") || "null");
    } catch {
      // A malformed request restores nothing.
    }
    const valid =
      saved &&
      typeof saved.top === "number" &&
      saved.top > 0 &&
      typeof saved.budgetMs === "number" &&
      saved.budgetMs > 0;
    if (!valid) {
      revealPage();
      return;
    }
    const rootStyle = document.documentElement.style;
    scrollRestore = {
      top: saved.top,
      deadline: performance.now() + saved.budgetMs,
      y: window.scrollY,
      layout: layoutSize(),
      inputs: [],
      anchoring: {
        value: rootStyle.getPropertyValue("overflow-anchor"),
        priority: rootStyle.getPropertyPriority("overflow-anchor"),
      },
    };
    // Scroll anchoring follows late layout above the reader without resizing the page,
    // which would look like the reader's own scroll.
    rootStyle.setProperty("overflow-anchor", "none", "important");
    for (let i = 0; i < USER_SCROLL_EVENTS.length; i++) {
      window.addEventListener(USER_SCROLL_EVENTS[i], onRestoreInput, {
        capture: true,
        passive: true,
      });
    }
    applyScrollRestore();
  }

  // Report the reader's offset, at most once per frame, so the parent can
  // restore it on the next mount. A report made before the channel connects
  // is replayed on connect.
  let scrollReportFrame = 0;
  let scrollReportMissed = false;
  function onScroll() {
    if (scrollRestore && readerMovedDuringRestore()) settleScrollRestore(true);
    if (spentRestoreTop !== null) {
      // The browser delivers the spent restore's last write after it ends; that isn't the reader's.
      const restoreWrite = Math.abs(window.scrollY - spentRestoreTop) < 1;
      spentRestoreTop = null;
      if (restoreWrite) return;
    }
    if (scrollRestore || scrollReportFrame) return;
    scrollReportFrame = requestAnimationFrame(function () {
      scrollReportFrame = 0;
      if (scrollRestore) return;
      scrollReportMissed = !port;
      send({ type: T.scroll, top: window.scrollY });
    });
  }

  // Center the first active range (Ranges have no scrollIntoView) only if it is
  // off-screen; during a restore, judge that at the saved offset, not a clamp.
  function scrollActiveIntoView() {
    const r = activeRanges && activeRanges[0];
    if (!r) return;
    const rect = r.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) return;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const top = window.scrollY + rect.top;
    const viewTop = scrollRestore ? scrollRestore.top : window.scrollY;
    if (top >= viewTop && top + rect.height <= viewTop + vh) return; // already fully visible
    const target = top - vh / 2 + rect.height / 2;
    settleScrollRestore(true);
    window.scrollTo({ top: target < 0 ? 0 : target, behavior: "smooth" });
  }

  function rectOf(range) {
    var list = range.getClientRects();
    var r = list && list.length ? list[0] : range.getBoundingClientRect();
    return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
  }

  function caretRange(x, y) {
    if (document.caretRangeFromPoint) return document.caretRangeFromPoint(x, y);
    if (document.caretPositionFromPoint) {
      var p = document.caretPositionFromPoint(x, y);
      if (!p) return null;
      var r = document.createRange();
      r.setStart(p.offsetNode, p.offset);
      r.collapse(true);
      return r;
    }
    return null;
  }

  // The current non-empty selection, or null if collapsed/empty.
  function currentSelection() {
    var sel = window.getSelection();
    if (!sel || sel.rangeCount === 0) return null;
    var text = sel.toString();
    if (sel.isCollapsed || !text.trim()) return null;
    return { range: sel.getRangeAt(0), text: text };
  }

  function emitSelection(reflow, shortcutCode) {
    var s = currentSelection();
    if (s) {
      var anchor = selectionAnchor(s.range, s.text);
      if (!anchor) return false;
      var rect = rectOf(s.range);
      if (
        shortcutCode &&
        (rect.right <= 0 ||
          rect.bottom <= 0 ||
          rect.left >= window.innerWidth ||
          rect.top >= window.innerHeight ||
          rect.top === rect.bottom ||
          rect.left === rect.right)
      )
        return false;
      var message = {
        type: T.selection,
        text: anchor.text,
        occ: anchor.occ,
        prefix: anchor.prefix,
        suffix: anchor.suffix,
        selector: anchor.selector,
        rect: rect,
        reflow: reflow,
      };
      if (shortcutCode) message.shortcut = { code: shortcutCode, revision: shortcutRevision };
      send(message);
      return true;
    }
    return false;
  }

  // Drop the native selection once it's covered by a saved comment, so the
  // browser's ::selection stops masking the (lower-priority) Custom Highlight.
  // Matches on normalized text so collapsed rendered whitespace still compares
  // equal to the comment's stored anchor_content.
  function clearSelectionIfCommented() {
    var s = currentSelection();
    if (!s) return;
    var selText = normWs(s.text).norm.trim();
    if (!selText) return;
    for (var i = 0; i < comments.length; i++) {
      if (normWs(comments[i].anchor_content || "").norm.trim() === selText) {
        var sel = window.getSelection();
        if (sel) sel.removeAllRanges();
        return;
      }
    }
  }

  function onMouseUp(e) {
    var s = currentSelection();
    if (s) {
      var anchor = selectionAnchor(s.range, s.text);
      if (!anchor) return;
      send({
        type: T.selection,
        text: anchor.text,
        occ: anchor.occ,
        prefix: anchor.prefix,
        suffix: anchor.suffix,
        selector: anchor.selector,
        rect: rectOf(s.range),
      });
      return;
    }
    // A plain click (collapsed selection) — did it land inside a comment range?
    var cr = caretRange(e.clientX, e.clientY);
    if (cr) {
      for (var i = 0; i < ranges.length; i++) {
        if (ranges[i].range.isPointInRange(cr.startContainer, cr.startOffset)) {
          send({ type: T.commentClick, id: ranges[i].id });
          return;
        }
      }
    }
    send({ type: T.selectionCleared });
  }

  // A plain click on a link. Panel mode keeps the top page out of it: an
  // in-bundle link whose effective target (`target`, else the first
  // `<base target>`) is `_top`/`_parent`/`_blank` navigates the frame itself;
  // a link naming another workspace file is posted to the parent to open in the
  // file viewer; an external site opens a new tab; other in-bundle clicks stay
  // native. Visit mode: cross-origin -> tab, `_top`/`_parent` -> frame.
  function onDocumentClick(e) {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.defaultPrevented) {
      return;
    }
    var target = e.target;
    if (!target || target.nodeType !== 1) return;
    var anchor = target.closest("a[href]");
    if (!anchor) return;
    // The first `v1/artifacts` marks the route boundary; a bundle's own files
    // may contain that segment again deeper in the path.
    // The srcdoc head handles fragment-only links after report click handlers.
    if (panelBase && /^\s*#/.test(anchor.getAttribute("href"))) return;
    var m = /^(.*?\/v1\/artifacts\/[^/]+\/)/.exec(documentUrl.pathname);
    if (!m) return;
    var url;
    try {
      url = new URL(anchor.href, documentUrl.href);
    } catch {
      return;
    }
    var sameOrigin = url.protocol === documentUrl.protocol && url.host === documentUrl.host;
    var inBundle = sameOrigin && url.pathname.indexOf(m[1]) === 0;
    if (!VISIT) {
      // A workspace file outside this artifact: the parent resolves the raw
      // href against its own base, since URL resolution clamps a `..` above
      // the token segment and would lose the target.
      if (url.protocol === "file:" || (sameOrigin && !inBundle)) {
        e.preventDefault();
        send({ type: T.openPath, href: anchor.getAttribute("href"), base: document.baseURI });
        return;
      }
      if (url.protocol !== "http:" && url.protocol !== "https:") return;
      if (inBundle) {
        // Capture runs before the page's own handlers, so only a target that
        // would leave the frame is taken over; a download stays native.
        var effectiveTarget = anchor.getAttribute("target");
        if (effectiveTarget === null) {
          var baseEl = document.querySelector("base[target]");
          effectiveTarget = baseEl ? baseEl.getAttribute("target") : "";
        }
        effectiveTarget = (effectiveTarget || "").toLowerCase();
        if (
          !anchor.hasAttribute("download") &&
          (effectiveTarget === "_top" ||
            effectiveTarget === "_parent" ||
            effectiveTarget === "_blank")
        ) {
          e.preventDefault();
          window.location.assign(url.href);
        }
        return;
      }
      e.preventDefault();
      window.open(url.href, "_blank", "noopener,noreferrer");
      return;
    }
    if (url.protocol !== "http:" && url.protocol !== "https:") return;
    var linkTarget = (anchor.getAttribute("target") || "").toLowerCase();
    if (sameOrigin && (linkTarget === "_top" || linkTarget === "_parent")) {
      e.preventDefault();
      window.location.assign(url.href);
      return;
    }
    if (!sameOrigin) {
      e.preventDefault();
      window.open(url.href, "_blank", "noopener");
      return;
    }
    if (inBundle) {
      return;
    }
    e.preventDefault();
    window.open(url.href, "_blank", "noopener");
  }

  // Also react to programmatic / keyboard selection (mouseup alone misses
  // these, and Playwright's select_text drives selection without a mouse).
  // Debounced; only emits for a non-empty selection so a collapse here never
  // clears the active comment (mouseup owns the clear path).
  var selTimer = null;
  var reflowOnly = true;
  function scheduleSelection(reflow) {
    if (!reflow) reflowOnly = false;
    if (selTimer) clearTimeout(selTimer);
    selTimer = setTimeout(function () {
      var onlyReflowed = reflowOnly;
      selTimer = null;
      reflowOnly = true;
      emitSelection(onlyReflowed);
    }, 150);
  }
  document.addEventListener("selectionchange", function () {
    scheduleSelection(false);
  });
  window.addEventListener("resize", function () {
    scheduleSelection(true);
  });

  function onAddCommentKey(e) {
    if (
      !e.isTrusted ||
      e.defaultPrevented ||
      e.repeat ||
      e.isComposing ||
      e.keyCode === 229 ||
      e.key === "Process" ||
      e.getModifierState("AltGraph") ||
      isEditableTarget(e.target) ||
      isEditableTarget(document.activeElement)
    )
      return;
    var matched = addCommentBindings.some(function (binding) {
      return (
        (e.code === binding.code || (binding.code === "Digit*" && /^Digit[0-9]$/.test(e.code))) &&
        e.ctrlKey === binding.ctrl &&
        e.metaKey === binding.meta &&
        e.altKey === binding.alt &&
        e.shiftKey === binding.shift
      );
    });
    if (!matched || !emitSelection(false, e.code)) return;
    clearTimeout(selTimer);
    selTimer = null;
    reflowOnly = true;
    e.preventDefault();
    e.stopImmediatePropagation();
  }

  function zoomAction(e) {
    if (!(e.metaKey || e.ctrlKey) || e.altKey) return null;
    if (e.key === "=" || e.key === "+" || e.code === "NumpadAdd") return "in";
    if (e.key === "-" || e.key === "_" || e.code === "NumpadSubtract") return "out";
    if (e.key === "0" || e.code === "Numpad0") return "reset";
    return null;
  }

  function onZoomKey(e) {
    if (e.defaultPrevented) return;
    var action = zoomAction(e);
    if (!action) return;
    e.preventDefault();
    send({ type: T.zoom, action: action });
  }

  /** Measure the document's natural reading width (CSS px + scrollbar), or null if responsive/uncapped. */
  function measureContentWidth() {
    try {
      var meta = document.querySelector('meta[name="viewport" i]');
      if (meta) {
        var metaContent = meta.getAttribute("content") || "";
        var match = /(?:^|[,\s;])width\s*=\s*(\d+(?:\.\d+)?)(?=$|[,\s;])/i.exec(metaContent);
        if (match) {
          var declared = Number(match[1]);
          if (Number.isFinite(declared) && declared > 0) return Math.round(declared + 16);
        }
      }
      var body = document.body;
      if (!body) return null;
      var bodyStyle = window.getComputedStyle(body);
      var bodyHasMaxWidth = bodyStyle.maxWidth && bodyStyle.maxWidth.endsWith("px");
      var bodyPadding =
        (parseFloat(bodyStyle.paddingLeft) || 0) + (parseFloat(bodyStyle.paddingRight) || 0);
      var bodyMargin = bodyHasMaxWidth
        ? 0
        : (parseFloat(bodyStyle.marginLeft) || 0) + (parseFloat(bodyStyle.marginRight) || 0);
      var bodyExtra = bodyPadding + bodyMargin;
      var maxCap = 0;
      var checkEl = function (el) {
        if (!el || el.nodeType !== 1) return;
        var cs = window.getComputedStyle(el);
        var mw = cs.maxWidth;
        if (mw && mw.endsWith("px")) {
          var n = parseFloat(mw);
          if (Number.isFinite(n) && n > 0) {
            var total =
              el === body
                ? n + (cs.boxSizing === "border-box" ? 0 : bodyPadding)
                : n + (bodyHasMaxWidth ? 0 : bodyExtra);
            if (total > maxCap) maxCap = total;
          }
        }
      };
      checkEl(body);
      var children = body.children;
      for (var i = 0; i < children.length; i++) {
        var child = children[i];
        checkEl(child);
        var grand = child.children;
        for (var j = 0; j < grand.length; j++) {
          checkEl(grand[j]);
        }
      }
      var docEl = document.documentElement;
      var scrollW = Math.max(docEl ? docEl.scrollWidth : 0, body.scrollWidth || 0);
      var clientW = docEl ? docEl.clientWidth : window.innerWidth;
      var overflowW = scrollW > clientW + 1 ? scrollW : 0;
      var best = Math.max(maxCap, overflowW);
      return best > 0 ? Math.round(best + 16) : null;
    } catch {
      return null;
    }
  }

  window.addEventListener("message", function (e) {
    var d = e.data;
    if (!d || d.source !== SRC || d.nonce !== NONCE) return;
    if (d.type === T.init && e.ports && e.ports[0]) {
      VISIT = d.visit === true;
      port = e.ports[0];
      addCommentBindings = [];
      shortcutRevision = 0;
      if (!VISIT) {
        window.addEventListener("keydown", onZoomKey);
        window.addEventListener("keydown", onAddCommentKey, true);
      }
      port.onmessage = function (ev) {
        var m = ev.data;
        if (!m) return;
        if (m.type === T.restoreScroll) {
          startScrollRestore(m.restoreScroll);
        } else if (m.type === T.setAddCommentShortcut) {
          if (
            VISIT ||
            m.source !== SRC ||
            m.nonce !== NONCE ||
            !Number.isSafeInteger(m.revision) ||
            m.revision <= 0
          )
            return;
          addCommentBindings = Array.isArray(m.bindings) ? m.bindings : [];
          shortcutRevision = m.revision;
        } else if (m.type === T.setComments) {
          comments = Array.isArray(m.comments) ? m.comments : [];
          // If a newly-arrived comment covers the still-active native selection
          // (i.e. the user just saved a comment on it), drop that selection.
          // The browser's ::selection paints over Custom Highlights, so the range
          // would stay grey — masking the yellow highlight — until the user
          // clicked elsewhere to collapse it. Keeping the selection during
          // compose is intentional; we only clear once the comment exists.
          clearSelectionIfCommented();
          repaint();
        } else if (m.type === T.setActive) {
          var next = m.active && m.active.anchor_content ? m.active : null;
          var prevKey = active
            ? active.comment_id || active.anchor_content + "#" + active.occ
            : null;
          var nextKey = next ? next.comment_id || next.anchor_content + "#" + next.occ : null;
          active = next;
          repaint();
          // Only scroll when a comment becomes newly active (e.g. clicked in the
          // panel), so list refreshes that keep the same active comment don't
          // yank the reader's scroll position.
          const explicit = activeSynced;
          activeSynced = true;
          if (nextKey && nextKey !== prevKey) {
            if (explicit) settleScrollRestore(true);
            scrollActiveIntoView();
          }
        }
      };
      if (e.data.restoreScroll && !scrollRestore) startScrollRestore(e.data.restoreScroll);
      send({ type: T.ready, pathname: documentUrl.pathname, contentWidth: measureContentWidth() });
      if (scrollReportMissed) onScroll();
    }
  });

  document.addEventListener("click", onDocumentClick, true);
  document.addEventListener("mouseup", onMouseUp, true);
  window.addEventListener("scroll", onScroll, { passive: true });
  startScrollRestore();
})();
