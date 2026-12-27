// GraphView: the graph canvas, on VivaGraphJS 1.0 (alpha, vendored WebGL).
//
// It replaced a Sigma.js view (see git history) and keeps that view's look and
// interaction model:
//   click node            highlight it + its neighbourhood (NOT a multi-selection)
//   shift/⌘/ctrl-click    toggle the node (or edge) in the multi-selection
//   ctrl/⌘-drag on empty  lasso: replaces the selection; +shift extends it
//   right-click           inspector (node or edge)
//   double-click node     expand
//   click empty space     clear highlight + multi-selection
//   drag node             move it (the rest stays put)
//
// Model: Auryn's nodeData / edgeData are the source of truth. An ngraph.graph holds
// only what is *drawn* (hidden categories are removed from it; path / selected
// nodes always kept). The multi-selection and the single highlight are kept here
// and shown through the view's SELECTED flag; Viva's own select module is
// detached because it treats every click as a selection.
//
// Layout is driven, not left running: a fresh load is laid out off-screen for a
// short time budget, polished briefly, then stopped; an expansion pins every
// existing node so only the newcomers move. No camera following or auto-rotation
// after the first fit — nothing drifts or jumps once it has settled.
//
// Edges (arrowheads, edge picking, highlights, labels) come from viva-edges.js.

import { vivaEdges } from "./viva-edges.js";

const Viva = window.Viva;

const BACKGROUND = "#0a0c10"; // = --bg in app.css
const COMMUNITY_PALETTE = [
  "#6ea8fe", "#f2a65a", "#5fd0a6", "#e56b8c", "#b990f5", "#56c9d6", "#d9c46a",
  "#8fbf6a", "#ef8b6a", "#7f9cf5", "#d98ad6", "#6ac2b3", "#c98f7a", "#9aa7ff",
];
const COMMUNITY_OTHER = "#5a6270";
const SELECTED = 2; // the view's flag bit (flags.js)

// Focus look — the same as the former Sigma view: focused nodes keep their
// colour, everything else greys out; lit edges are slate blue, the rest recede.
// Colours are 0xRRGGBBAA.
const DIM_NODE = 0x878c96ff;  // how Sigma's rgba(120,128,140,0.16) actually shows
const EDGE_HL = 0x7290c8ff;   // #7290c8
const EDGE_DIM = 0x171b23ff;  // #171b23
const EDGE_GONE = 0x171b2301; // (alpha 0 would mean "default colour" to Viva)
// Viva's own selection look (amber fill, rings, alpha dimming) is switched off:
// the colours above say what is in focus; flags only enlarge nodes.
const FLAT_STYLES = {
  pointedColor: 0, selectedColor: 0, pointedRing: 0, selectedRing: 0, focusedRing: 0,
  ringGap: 0, ringWidth: 0, litLinkColor: 0, litLinkAlpha: 0, dimAlpha: 1,
  pointedScale: 1.5, pointedMinSize: 10, selectedScale: 1.4, selectedMinSize: 10,
};

// Layout budgets (ms). Off-screen = synchronous steps before the next paint.
const FRESH_OFFSCREEN_MS = 350;
const FRESH_POLISH_MS = 1200;
const FRESH_POLISH_BIG_MS = 6000;    // big graphs converge slower on the CPU
const GROW_OFFSCREEN_MS = 60;
const GROW_POLISH_MS = 600;

const edgeKey = (e) => `${e.from}|${e.type}|${e.to}`;
const isMod = (e) => !!(e && (e.shiftKey || e.metaKey || e.ctrlKey));

export class GraphView {
  constructor(container, opts = {}) {
    if (!Viva) throw new Error("VivaGraph bundle not loaded (js/vendor/vivagraph.min.js)");
    this.kind = "viva";
    this.container = container;
    this.palette = opts.palette;
    this.prefs = opts.prefs;
    this.onSelect = opts.onSelect || (() => {});
    this.onInspect = opts.onInspect || (() => {});
    this.onInspectEdge = opts.onInspectEdge || (() => {});
    this.onExpand = opts.onExpand || (() => {});
    this.onCountsChanged = opts.onCountsChanged || (() => {});
    this.onSelectionChanged = opts.onSelectionChanged || (() => {});

    this.nodeData = new Map(); // id -> serialized node {id,label,name,properties}
    this.edgeData = new Map(); // "from|type|to" -> {from,to,type,properties}
    this.selectedId = null;        // single highlight (plain click)
    this.selectedEdgeKey = null;   // single edge highlight (plain click)
    this._selNodes = new Set();    // multi-selected node ids
    this._selEdges = new Set();    // multi-selected edge keys
    this._pathNodes = null;
    this._pathEdgeKeys = null;
    this._colorMode = "category";
    this._nodeCommunity = new Map();
    this._communityColor = new Map();
    this._layoutToken = 0;
    this._parked = new Map(); // id -> [x, y] of nodes hidden by a category filter
    this._pinned = null;
    this.hoveredId = null;
    this._focus = null; // {nodes:Set|null, links:Set} while something is in focus

    this.g = Viva.createGraph();
    this.viva = Viva.render(this.g, container, {
      background: BACKGROUND,
      start: "pivot",
      labels: true,
      run: false,                 // we drive the layout (see _layout)
      fit: { orient: false },     // never turn the drawing once it settles
      style: { colorBy: (n) => this._colorKey(n), palette: this._paletteMap() },
    });
    this.view = this.viva.view;
    this._installFocusStyling();
    this._fitter = this.view.getModule("fit");
    // Viva's select module makes every click a selection; Auryn separates the
    // single highlight from the multi-selection, so selection is ours.
    const sel = this.view.getModule("select");
    if (sel && sel.dispose) sel.dispose();
    this._restyle(); // re-apply the style module through the focus wrappers
    this._captionsOn = true;
    const labels = this.view.getModule("labels");
    if (labels) labels.update({ text: (n) => this._labelText(n) });
    this._edges = this.view.use(vivaEdges, {
      canvas: this.viva.canvas,
      selectedColor: "#7290c8",
      labelOf: (link) => (link.data && link.data.types ? link.data.types.join(" · ") : ""),
      onTap: (link, e) => this._tapEdge(link, e),
      onContextMenu: (link) => this._inspectEdge(link),
    });
    this._edges.setShowAllLabels(!!this.prefs.edgeLabels);
    this.view.use(this._lassoModule());
    // Viva's drag module carries every selected node along with a selected one;
    // here a drag moves only the node under the pointer (as the Sigma view did).
    const drag = this.view.getModule("drag");
    if (drag && drag.dispose) drag.dispose();
    this.view.use(this._dragModule());
    this.view.use(this._hoverModule());
    this._wireEvents(container);
  }

  // ---- events -----------------------------------------------------------
  _wireEvents(container) {
    const v = this.view;
    container.addEventListener("contextmenu", (e) => e.preventDefault());
    // Viva's e.node can be stale: it prefers the hovered node when the press is
    // near the last pointer position, but updates "hovered" a frame later — a
    // click right after a quick move lands on the node the pointer just left.
    // So the node (or edge) is picked again here, at the click point.
    v.on("tap", (e) => {
      if (e.button !== 0) return;
      const node = this._nodeAt(e);
      if (node) {
        if (isMod(e)) this.toggleSelect(node.id);
        else { this.select(node.id); this.onSelect(node.id); }
        e.preventDefault();
        return;
      }
      const link = this._edges.pickEdge(e.x, e.y);
      if (link) { this._tapEdge(link, e); e.preventDefault(); return; }
      if (isMod(e)) return; // the tail of a lasso, or a deliberate add: keep the selection
      const had = this.selectedId || this.selectedEdgeKey;
      this.selectedId = null;
      this.selectedEdgeKey = null;
      if (this._selNodes.size || this._selEdges.size) this.clearSelection();
      else this._applyHighlight();
      if (had) this.onSelect(null);
    });
    v.on("doubletap", (e) => {
      const node = this._nodeAt(e);
      if (!node) return;
      e.preventDefault(); // no camera zoom: double-click means expand
      this.onExpand(node.id);
    });
    v.on("contextmenu", (e) => {
      const node = this._nodeAt(e);
      e.preventDefault && e.preventDefault();
      if (node) { this.select(node.id); this.onInspect(node.id); return; }
      const link = this._edges.pickEdge(e.x, e.y);
      if (link) this._inspectEdge(link);
    });
  }

  _nodeAt(e) {
    const hit = this.view.pick(e.x, e.y, { pointerType: e.pointerType });
    return hit && hit.node ? hit.node : null;
  }

  _tapEdge(link, e) {
    const key = this._keyOf(link);
    if (!key) return;
    if (isMod(e)) this.toggleSelectEdge(key);
    else this.selectEdge(key);
  }

  _inspectEdge(link) {
    const key = this._keyOf(link);
    if (!key) return;
    this.selectEdge(key);
    this.onInspectEdge(key);
  }

  // Ctrl/⌘-drag on empty canvas draws a lasso (as in the former Sigma view). Shift extends.
  _lassoModule() {
    const self = this;
    return {
      name: "lasso",
      attach(ctx) {
        let box = null;
        const place = () => {
          const x0 = Math.min(box.x0, box.x1), y0 = Math.min(box.y0, box.y1);
          box.el.style.left = x0 + "px"; box.el.style.top = y0 + "px";
          box.el.style.width = Math.abs(box.x1 - box.x0) + "px";
          box.el.style.height = Math.abs(box.y1 - box.y0) + "px";
        };
        const close = () => { if (box) { box.el.remove(); box = null; } ctx.setCursor(null, 3); };
        ctx.input.add({
          name: "lasso",
          priority: 5, // before drag (a node press) and the camera
          cursor: "crosshair",
          press: (p) => p.button === 0 && (p.ctrlKey || p.metaKey) && !p.node,
          down(p) {
            const el = document.createElement("div");
            el.className = "select-box";
            self.container.appendChild(el);
            box = { id: p.id, x0: p.downX, y0: p.downY, x1: p.downX, y1: p.downY, el, add: !!p.shiftKey };
            place();
            ctx.setCursor("crosshair", 3);
          },
          dragstart() { return true; },
          drag(p) { if (!box || box.id !== p.id) return; box.x1 = p.x; box.y1 = p.y; place(); },
          dragend(p) {
            if (!box || box.id !== p.id) return;
            const b = box;
            close();
            if (Math.abs(b.x1 - b.x0) <= 3 && Math.abs(b.y1 - b.y0) <= 3) return; // a click, not a lasso
            const ids = ctx.nodesInRect(b.x0, b.y0, b.x1, b.y1).map((n) => n.id);
            const inSet = new Set(ids);
            const keys = [];
            for (const [k, e] of self.edgeData) if (inSet.has(e.from) && inSet.has(e.to)) keys.push(k);
            if (b.add) self.addToSelection(ids, keys);
            else self.setSelection(ids, keys);
          },
          up() { close(); },
          cancel() { close(); },
        });
        return { dispose: close };
      },
    };
  }

  // Drag a node: only that node moves, and it stays where it is dropped. The node
  // is picked at the press point (Viva's press node can be stale, see _wireEvents).
  _dragModule() {
    const self = this;
    return {
      name: "node-drag",
      attach(ctx) {
        const DRAGGED = 4;
        const drags = new Map(); // pointerId -> {node, layout, wasPinned, ox, oy}
        const nodeAt = (p) => {
          const hit = ctx.view.pick(p.downX, p.downY, { pointerType: p.pointerType });
          return hit && hit.node ? hit.node : null;
        };
        const end = (pointerId) => {
          const d = drags.get(pointerId);
          if (!d) return;
          drags.delete(pointerId);
          const alive = !!self.g.getNode(d.node.id);
          if (alive && d.layout === ctx.layout && !d.wasPinned) d.layout.pinNode(d.node, false);
          if (alive) ctx.flags.set(d.node.id, DRAGGED, false);
          ctx.setCursor(null, 2);
        };
        ctx.input.add({
          name: "node-drag",
          priority: 20,
          cursor: "grab",
          // modifier presses are clicks/lassos: shift/⌘/ctrl toggle, ⌘/ctrl-drag lassoes
          press: (p) => p.button === 0 && !p.shiftKey && !p.ctrlKey && !p.metaKey && !!nodeAt(p),
          dragstart(p) {
            const node = nodeAt(p);
            if (!node) return false;
            const layout = ctx.layout;
            const pos = layout.getNodePosition(node.id);
            const at = ctx.toScreen(pos.x, pos.y, 0);
            const wasPinned = layout.isNodePinned(node);
            layout.pinNode(node, true); // a running layout must not pull it away
            ctx.flags.set(node.id, DRAGGED, true);
            drags.set(p.id, { node, layout, wasPinned, ox: at ? at.x - p.downX : 0, oy: at ? at.y - p.downY : 0 });
            ctx.setCursor("grabbing", 2);
            return true;
          },
          drag(p) {
            const d = drags.get(p.id);
            if (!d || d.layout !== ctx.layout || !self.g.getNode(d.node.id)) return;
            const to = ctx.fromScreen(p.x + d.ox, p.y + d.oy);
            if (!to) return;
            d.layout.setNodePosition(d.node.id, to[0], to[1]);
            ctx.view.invalidate();
          },
          dragend(p) { end(p.id); },
          cancel(p) { end(p.id); },
        });
        return { dispose() { for (const id of [...drags.keys()]) end(id); } };
      },
    };
  }

  // Hovering a node focuses it like Sigma does: it and its neighbours stay lit.
  _hoverModule() {
    const self = this;
    return {
      name: "hover-focus",
      attach(ctx) {
        let raf = 0, point = null;
        const onFrame = () => {
          raf = 0;
          const dragging = ctx.input.dragging && ctx.input.dragging();
          const hit = point && !dragging ? ctx.pick(point.x, point.y, { pointerType: point.pointerType }) : null;
          const id = hit && hit.node ? hit.node.id : null;
          if (id !== self.hoveredId) { self.hoveredId = id; self._applyFocus(); }
        };
        ctx.input.add({
          name: "hover-focus",
          priority: 25,
          hover(p) { point = p; if (!raf) raf = requestAnimationFrame(onFrame); },
        });
        return { dispose() { if (raf) cancelAnimationFrame(raf); } };
      },
    };
  }

  // Route the style module's colours through a focus filter, and keep Viva's own
  // selection styling off. The style module calls these on every graph change.
  _installFocusStyling() {
    const v = this.view;
    const setNode = v.setNodeColor.bind(v), setLink = v.setLinkColor.bind(v), setStyles = v.setStyles.bind(v);
    let baseNode, baseLink;
    const call = (c, x) => (typeof c === "function" ? c(x) : c);
    const nodeFn = (node) => {
      const f = this._focus;
      return f && f.nodes && !f.nodes.has(node.id) ? DIM_NODE : call(baseNode, node);
    };
    const linkFn = (link) => {
      const f = this._focus;
      if (!f) return call(baseLink, link);
      if (f.links.has(link)) return EDGE_HL;
      // Viva draws links of flagged (selected / hovered) nodes in its on-top pass,
      // over other nodes; a dim one there would streak across them (Sigma keeps
      // edges under nodes), so it fades out instead — it's background-dark anyway.
      return f.raised.has(link.fromId) || f.raised.has(link.toId) ? EDGE_GONE : EDGE_DIM;
    };
    v.setNodeColor = (c) => { baseNode = c; setNode(nodeFn); };
    v.setLinkColor = (c) => { baseLink = c; setLink(linkFn); };
    v.setStyles = (st) => setStyles({ ...st, ...FLAT_STYLES });
    setStyles(FLAT_STYLES);
    this._repaintFocus = () => { setNode(nodeFn); setLink(linkFn); };
  }

  // What is in focus, by the former Sigma view's rules:
  // the hovered — else clicked — node with its neighbourhood, or a clicked edge's
  // ends; plus the multi-selection and a shown path. null: nothing, full colour.
  _computeFocus() {
    const g = this.g;
    let hoodN = null, hoodL = null;
    const focusId = (this.hoveredId && g.getNode(this.hoveredId)) ? this.hoveredId : this.selectedId;
    if (focusId && g.getNode(focusId)) {
      hoodN = new Set([focusId]); hoodL = new Set();
      g.forEachLinkedNode(focusId, (other, link) => { hoodN.add(other.id); hoodL.add(link); });
    } else if (this.selectedEdgeKey) {
      const e = this.edgeData.get(this.selectedEdgeKey);
      const l = e && g.getLink(e.from, e.to);
      if (l) { hoodN = new Set([e.from, e.to]); hoodL = new Set([l]); }
    }
    const nodeFocus = this._selNodes.size > 0 || !!this._pathNodes || !!hoodN;
    const linkFocus = nodeFocus || this._selEdges.size > 0;
    if (!linkFocus) return null;
    const links = new Set(hoodL || []);
    const addKeys = (keys) => {
      for (const k of keys) {
        const e = this.edgeData.get(k);
        const l = e && g.getLink(e.from, e.to);
        if (l) links.add(l);
      }
    };
    addKeys(this._selEdges);
    if (this._pathEdgeKeys) addKeys(this._pathEdgeKeys);
    for (const id of this._selNodes) {
      if (!g.getNode(id)) continue;
      g.forEachLinkedNode(id, (other, link) => { if (this._selNodes.has(other.id)) links.add(link); });
    }
    let nodes = null;
    if (nodeFocus) {
      nodes = new Set(hoodN || []);
      for (const id of this._selNodes) nodes.add(id);
      if (this._pathNodes) for (const id of this._pathNodes) nodes.add(id);
    }
    const raised = new Set(this._selNodes);
    if (this.selectedId) raised.add(this.selectedId);
    if (this.hoveredId) raised.add(this.hoveredId);
    if (this._pathNodes) for (const id of this._pathNodes) raised.add(id);
    return { nodes, links, raised };
  }

  _applyFocus() {
    const was = this._focus;
    this._focus = this._computeFocus();
    if (!was && !this._focus) return;
    this._repaintFocus();
    this._edges.setFocus(this._focus ? [...this._focus.links] : null);
    const labels = this.view.getModule("labels");
    if (labels && labels.refresh) labels.refresh();
  }

  // Captions as Sigma shows them: everything (by Viva's density rules) at rest;
  // in focus only the focused node, the selection, and a shown path.
  _labelText(node) {
    const text = (node.data && node.data.label) || "";
    const f = this._focus;
    if (!f || !f.nodes) return text;
    const id = node.id;
    if (id === (this.hoveredId || this.selectedId)) return text;
    if (this._pathNodes && this._pathNodes.has(id)) return text;
    // Every selected node is captioned (Viva's label placement keeps them from
    // overlapping, as Sigma's label grid does for a big selection).
    if (this._selNodes.has(id)) return text;
    return "";
  }

  // ---- highlight & selection flags ---------------------------------------
  // The view's SELECTED flag marks the multi-selection, the single highlight and
  // a shown path (it only enlarges them; the focus colours come from _applyFocus).
  _applyHighlight() {
    const want = new Set(this._selNodes);
    if (this.selectedId) want.add(this.selectedId);
    if (this._pathNodes) for (const id of this._pathNodes) want.add(id);
    const f = this.view.flags;
    for (const id of f.ids(SELECTED)) if (!want.has(id)) f.set(id, SELECTED, false);
    for (const id of want) if (this.g.getNode(id)) f.set(id, SELECTED, true);
    this._updateEdgeHighlight();
    this._applyFocus();
  }

  _reportSelection() {
    this.onSelectionChanged(this._selNodes.size, this._selEdges.size);
  }

  // ---- edges ------------------------------------------------------------
  // The first relationship a drawn link stands for (the inspector shows one).
  _keyOf(link) {
    const keys = link && link.data && link.data.keys;
    return keys && keys.length ? keys[0] : null;
  }

  _pairsOf(keys) {
    const pairs = [];
    for (const k of keys) {
      const e = this.edgeData.get(k);
      if (e) pairs.push([e.from, e.to]);
    }
    return pairs;
  }

  _updateEdgeHighlight() {
    const sel = new Set(this._selEdges);
    if (this.selectedEdgeKey) sel.add(this.selectedEdgeKey);
    this._edges.setSelected(this._pairsOf(sel));
    this._edges.setPath(this._pathEdgeKeys ? this._pairsOf(this._pathEdgeKeys) : []);
  }

  selectEdge(key) {
    this.selectedEdgeKey = this.edgeData.has(key) ? key : null;
    this.selectedId = null;
    this._applyHighlight();
  }

  toggleSelectEdge(key) {
    if (!this.edgeData.has(key)) return;
    this._selEdges.has(key) ? this._selEdges.delete(key) : this._selEdges.add(key);
    this._applyHighlight();
    this._reportSelection();
  }

  getEdge(key) { return this.edgeData.get(key); }

  // ---- colour -----------------------------------------------------------
  _colorKey(node) {
    const d = node.data || {};
    if (this._colorMode === "community") {
      const c = this._nodeCommunity.get(node.id);
      return c == null ? "c:other" : "c:" + c;
    }
    return d.category;
  }

  _paletteMap() {
    const map = {};
    if (this._colorMode === "community") {
      for (const [cid, hex] of this._communityColor) map["c:" + cid] = hex;
      map["c:other"] = COMMUNITY_OTHER;
      return map;
    }
    for (const n of this.nodeData.values()) {
      if (!(n.label in map)) map[n.label] = this.palette.colorFor(n.label);
    }
    return map;
  }

  _restyle() {
    const style = this.view.getModule("style");
    if (style) style.update({ colorBy: (n) => this._colorKey(n), palette: this._paletteMap() });
  }

  // ---- drawn subset -----------------------------------------------------
  _passesFilter(id) {
    const n = this.nodeData.get(id);
    return !!n && this.palette.isVisible(n.label);
  }

  // Selected / path nodes are drawn even when their category is hidden.
  _wanted(id) {
    return this._passesFilter(id)
      || this._selNodes.has(id)
      || id === this.selectedId
      || (this._pathNodes && this._pathNodes.has(id));
  }

  // Make the ngraph graph match the visible part of the model. One drawn link
  // per direction; its data carries every relationship type and key it stands for.
  _sync() {
    const g = this.g;
    g.beginUpdate();
    const drop = [];
    g.forEachNode((node) => { if (!this.nodeData.has(node.id) || !this._wanted(node.id)) drop.push(node.id); });
    const layout = this.viva.layout;
    for (const id of drop) {
      // Hidden by a filter (still in the model): remember where it was, so showing
      // its category again puts it back there instead of at the layout's origin.
      if (this.nodeData.has(id) && layout && layout.getBody(id)) {
        const p = layout.getNodePosition(id);
        this._parked.set(id, [p.x, p.y]);
      }
      g.removeNode(id);
    }
    const unparked = [];
    for (const [id, n] of this.nodeData) {
      if (!this._wanted(id) || g.getNode(id)) continue;
      g.addNode(id, { label: n.name, category: n.label });
      if (this._parked.has(id)) unparked.push(id);
    }
    const want = new Map(); // "from\u0000to" -> {from, to, types, keys}
    for (const [k, e] of this.edgeData) {
      if (e.from === e.to) continue;
      if (!g.getNode(e.from) || !g.getNode(e.to)) continue;
      const pk = e.from + "\u0000" + e.to;
      let d = want.get(pk);
      if (!d) want.set(pk, (d = { from: e.from, to: e.to, types: [], keys: [] }));
      if (!d.types.includes(e.type)) d.types.push(e.type);
      d.keys.push(k);
    }
    const stale = [];
    let relabel = false;
    g.forEachLink((link) => {
      const pk = link.fromId + "\u0000" + link.toId;
      const d = want.get(pk);
      if (!d) { stale.push(link); return; }
      const cur = link.data || {};
      const same = (x, y) => !!x && !!y && x.length === y.length && x.every((v, i) => v === y[i]);
      if (!same(cur.keys, d.keys) || !same(cur.types, d.types)) {
        link.data = { types: d.types, keys: d.keys };
        relabel = true;
      }
      want.delete(pk);
    });
    for (const link of stale) g.removeLink(link);
    for (const d of want.values()) g.addLink(d.from, d.to, { types: d.types, keys: d.keys });
    g.endUpdate();
    if (unparked.length && layout) {
      for (const id of unparked) {
        const [x, y] = this._parked.get(id);
        this._parked.delete(id);
        layout.setNodePosition(id, x, y);
      }
      this.view.invalidate();
    }
    if (relabel) this._edges.refreshLabels();
    this._applyHighlight();
  }

  _emitCounts() {
    const counts = {};
    for (const n of this.nodeData.values()) counts[n.label] = (counts[n.label] || 0) + 1;
    this.onCountsChanged(this.nodeData.size, this.edgeData.size, counts);
  }

  _dropEdgesOf(id) {
    for (const [k, e] of this.edgeData) {
      if (e.from !== id && e.to !== id) continue;
      this.edgeData.delete(k);
      this._selEdges.delete(k);
      if (this.selectedEdgeKey === k) this.selectedEdgeKey = null;
    }
  }

  // ---- layout -----------------------------------------------------------
  // `fresh`: a new drawing — pivot start, off-screen budget, polish, fit once.
  // Otherwise the drawing grows: `pinned` (the nodes that were already there)
  // hold still while the newcomers settle, then everything stops.
  _layout({ fresh = false, pinned = null } = {}) {
    const token = ++this._layoutToken;
    clearTimeout(this._polishTimer);
    if (this._offSettled) { this._offSettled(); this._offSettled = null; } // a restart mid-polish
    this._unpin();
    this.viva.pause();
    if (this.g.getNodesCount() === 0) return;
    const run = () => {
      if (token !== this._layoutToken) return;
      this.viva.pause();
      const layout = this.viva.layout;
      if (pinned && pinned.size) {
        this._pinned = [];
        for (const id of pinned) {
          const node = this.g.getNode(id);
          if (node && !layout.isNodePinned(node)) { layout.pinNode(node, true); this._pinned.push(node); }
        }
      }
      // Off-screen: step synchronously, no paint in between.
      const budget = fresh ? FRESH_OFFSCREEN_MS : GROW_OFFSCREEN_MS;
      const t0 = performance.now();
      let stable = false;
      while (!stable && performance.now() - t0 < budget) stable = layout.step();
      if (fresh) { this._packComponents(); this._fitTight(); }
      else if (this._fitter) this._fitter.follow(false); // growing never moves the camera
      if (stable) { this._finishLayout(token, fresh); return; }
      // Polish on screen, briefly, then stop for good.
      const big = this.g.getNodesCount() > 5000;
      const polish = fresh ? (big ? FRESH_POLISH_BIG_MS : FRESH_POLISH_MS) : GROW_POLISH_MS;
      const onSettled = () => this._finishLayout(token, fresh);
      this.viva.on("settled", onSettled);
      this._offSettled = () => this.viva.off("settled", onSettled);
      this.viva.resume();
      this._polishTimer = setTimeout(() => this._finishLayout(token, fresh), polish);
    };
    if (fresh) this.viva.restart().then(run); // pivot start positions
    else run();
  }

  _finishLayout(token, fresh = false) {
    if (token !== this._layoutToken) return;
    clearTimeout(this._polishTimer);
    if (this._offSettled) { this._offSettled(); this._offSettled = null; }
    this.viva.pause();
    this._unpin();
    if (!this._fitter) return;
    if (!fresh) { this._fitter.follow(false); return; }
    // Frame the final shape once, components packed close, then hand the camera back to the user.
    this._packComponents();
    this._fitTight();
  }

  // The layout only pushes: disconnected components drift apart, and framing them all zooms far
  // out. Pack them instead, largest first, into rows shaped like the canvas, a small gap apart;
  // each component keeps its own shape.
  _packComponents() {
    const layout = this.viva.layout;
    const spring = (layout.simulator && layout.simulator.springLength()) || 10;
    const seen = new Set(), comps = [];
    this.g.forEachNode((start) => {
      if (seen.has(start.id)) return;
      const ids = [start.id];
      seen.add(start.id);
      for (let i = 0; i < ids.length; i++) {
        this.g.forEachLinkedNode(ids[i], (other) => { if (!seen.has(other.id)) { seen.add(other.id); ids.push(other.id); } });
      }
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const id of ids) {
        const q = layout.getNodePosition(id);
        x0 = Math.min(x0, q.x); x1 = Math.max(x1, q.x); y0 = Math.min(y0, q.y); y1 = Math.max(y1, q.y);
      }
      comps.push({ ids, x0, y0, w: x1 - x0, h: y1 - y0 });
    });
    if (comps.length < 2) return;
    const gap = spring * 3;
    comps.sort((a, b) => b.w * b.h - a.w * a.h || b.ids.length - a.ids.length);
    const area = comps.reduce((t, c) => t + (c.w + gap) * (c.h + gap), 0);
    const rect = this.container.getBoundingClientRect();
    const aspect = rect.width > 0 && rect.height > 0 ? rect.width / rect.height : 1.6;
    const rowWidth = Math.max(comps[0].w + gap, Math.sqrt(area * aspect));
    let x = 0, y = 0, rowH = 0;
    for (const c of comps) {
      if (x > 0 && x + c.w > rowWidth) { x = 0; y += rowH + gap; rowH = 0; }
      const dx = x - c.x0, dy = -y - (c.y0 + c.h); // the view's y points up: row one on top
      if (dx || dy) for (const id of c.ids) {
        const q = layout.getNodePosition(id);
        layout.setNodePosition(id, q.x + dx, q.y + dy);
      }
      x += c.w + gap; rowH = Math.max(rowH, c.h);
    }
    this.view.invalidate(); // physics may be paused already: redraw at the packed positions
  }

  // Frame every drawn node, with just enough margin for its label: the drawing fills the canvas.
  _fitTight() {
    const layout = this.viva.layout;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    this.g.forEachNode((node) => {
      const q = layout.getNodePosition(node.id);
      x0 = Math.min(x0, q.x); x1 = Math.max(x1, q.x); y0 = Math.min(y0, q.y); y1 = Math.max(y1, q.y);
    });
    if (x0 === Infinity) return;
    const spring = (layout.simulator && layout.simulator.springLength()) || 10;
    // a margin for the nodes' labels, which run right of the node: more room on that side
    const pad = Math.max((x1 - x0) * 0.05, (y1 - y0) * 0.05, spring * 2);
    this._frame(x0, y0, x1 + pad, y1, pad);
  }

  // Point the camera at a box of layout space (plus `pad` all round) so it just fills the canvas.
  // Viva's setViewBox frames max(half-height, half-width) as the half-height whatever the canvas's
  // shape, and scales it by the device pixel ratio (twice too far out on a Retina screen): give it
  // the half-height this canvas needs, in those units.
  _frame(x0, y0, x1, y1, pad) {
    if (this._fitter) this._fitter.follow(false);
    const rect = this.container.getBoundingClientRect();
    const aspect = rect.width > 0 && rect.height > 0 ? rect.width / rect.height : 1;
    const half = Math.max((y1 - y0) / 2 + pad, ((x1 - x0) / 2 + pad) / aspect) / (window.devicePixelRatio || 1);
    const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
    this.viva.scene.setViewBox({ left: cx, right: cx, top: cy + half, bottom: cy - half });
  }

  _unpin() {
    if (!this._pinned) return;
    const layout = this.viva.layout;
    for (const node of this._pinned) if (this.g.getNode(node.id)) layout.pinNode(node, false);
    this._pinned = null;
  }

  // Newcomers start where they'll end up: on a ring around the node they grew
  // from (as the Sigma view does), or beside an already-placed neighbour.
  _placeNewcomers(newIds, spawn) {
    const layout = this.viva.layout;
    const spring = (layout.simulator && layout.simulator.springLength()) || 10;
    if (spawn && this.g.getNode(spawn)) {
      const p = layout.getNodePosition(spawn);
      const ids = newIds.filter((id) => this.g.getNode(id));
      const R = Math.max(spring * 1.6, (ids.length * spring * 0.9) / (2 * Math.PI));
      const off = Math.random() * Math.PI * 2;
      ids.forEach((id, i) => {
        const a = off + (i / ids.length) * Math.PI * 2;
        const r = R * (0.85 + Math.random() * 0.3);
        layout.setNodePosition(id, p.x + Math.cos(a) * r, p.y + Math.sin(a) * r);
      });
      return;
    }
    const fresh = new Set(newIds);
    for (const id of newIds) {
      const node = this.g.getNode(id);
      if (!node) continue;
      let anchor = null;
      this.g.forEachLinkedNode(id, (other) => { if (!fresh.has(other.id)) { anchor = other; return true; } });
      if (!anchor) continue;
      const p = layout.getNodePosition(anchor.id);
      const a = Math.random() * Math.PI * 2, r = spring * (1 + Math.random());
      layout.setNodePosition(id, p.x + Math.cos(a) * r, p.y + Math.sin(a) * r);
    }
  }

  runLayout() { this._layout({ fresh: true }); }      // ↻ re-runs the whole layout
  animateLayout() { this._layout({}); }
  stopLayout() { this._layoutToken++; this._finishLayout(this._layoutToken); }

  // ---- data mutation ----------------------------------------------------
  merge(nodes = [], edges = [], { spawn = null, layout = true } = {}) {
    const wasDrawn = new Set();
    this.g.forEachNode((node) => { wasDrawn.add(node.id); });
    let added = 0;
    for (const n of nodes) {
      if (!this.nodeData.has(n.id)) added++;
      this.nodeData.set(n.id, n);
    }
    for (const e of edges) {
      if (!this.nodeData.has(e.from) || !this.nodeData.has(e.to)) continue;
      this.edgeData.set(edgeKey(e), e);
    }
    if (added > 0 && this._pathNodes && !this._showingPath) this.clearPath();
    this._restyle();
    this._sync();
    const newIds = [];
    this.g.forEachNode((node) => { if (!wasDrawn.has(node.id)) newIds.push(node.id); });
    if (newIds.length && layout) {
      if (wasDrawn.size === 0) this._layout({ fresh: true });
      else {
        this._placeNewcomers(newIds, spawn);
        this.view.invalidate();
        this._layout({ pinned: wasDrawn });
      }
    }
    this._emitCounts();
    return added;
  }

  setData(nodes, edges) {
    this.clear();
    this.merge(nodes, edges);
  }

  clear() {
    this._layoutToken++;
    clearTimeout(this._polishTimer);
    this._unpin();
    this.viva.pause();
    this.nodeData.clear();
    this.edgeData.clear();
    this.selectedId = null;
    this.selectedEdgeKey = null;
    this.hoveredId = null;
    this._edges.clearHover();
    this._parked = new Map();
    this._selNodes = new Set();
    this._selEdges = new Set();
    this._pathNodes = null;
    this._pathEdgeKeys = null;
    this._colorMode = "category";
    this._nodeCommunity = new Map();
    this._communityColor = new Map();
    this.g.clear();
    this._applyHighlight();
    this._reportSelection();
    this._emitCounts();
  }

  hideNode(id) {
    if (!this.nodeData.has(id)) return;
    const before = this.selectionCount();
    this.nodeData.delete(id);
    this._parked.delete(id); // a later re-add is a newcomer, not a returning node
    if (this.selectedId === id) this.selectedId = null;
    this._dropEdgesOf(id); // (its selected edges go too)
    this._selNodes.delete(id);
    this._sync();
    if (this.selectionCount() !== before) this._reportSelection();
    this._emitCounts();
  }

  // Drop every selected node (and its edges) and every selected edge from the
  // canvas — client-side only, the graph in the DB is untouched.
  removeSelection() {
    const ids = [...this._selNodes];
    const edgeKeys = [...this._selEdges];
    for (const k of edgeKeys) this.edgeData.delete(k);
    this._selNodes = new Set();
    this._selEdges = new Set();
    for (const id of ids) {
      this.nodeData.delete(id);
      this._parked.delete(id);
      this._dropEdgesOf(id);
      if (this.selectedId === id) this.selectedId = null;
    }
    this._sync();
    this._emitCounts();
    this._reportSelection();
    return { nodes: ids.length, edges: edgeKeys.length };
  }

  nodeIds() { return [...this.nodeData.keys()]; }
  order() { return this.nodeData.size; }
  hasNode(id) { return this.nodeData.has(id); }
  getNode(id) { return this.nodeData.get(id); }
  visibleCount() {
    let n = 0;
    for (const id of this.nodeData.keys()) if (this._passesFilter(id)) n++;
    return n;
  }

  // ---- selection --------------------------------------------------------
  // Single highlight (plain click / inspector / search pick). Not a multi-selection.
  select(id) {
    this.selectedId = id && this.nodeData.has(id) ? id : null;
    this.selectedEdgeKey = null;
    if (this.selectedId && !this.g.getNode(this.selectedId)) this._sync();
    else this._applyHighlight();
  }
  toggleSelect(id) {
    if (!this.nodeData.has(id)) return;
    this._selNodes.has(id) ? this._selNodes.delete(id) : this._selNodes.add(id);
    this._applyHighlight();
    this._reportSelection();
  }
  addToSelection(nodeIds = [], edgeKeys = []) {
    for (const id of nodeIds) if (this.nodeData.has(id)) this._selNodes.add(id);
    for (const k of edgeKeys) if (this.edgeData.has(k)) this._selEdges.add(k);
    this._sync();
    this._reportSelection();
  }
  // Replace the whole selection (query results, expansions, lasso). `fit` frames it.
  setSelection(nodeIds = [], edgeKeys = [], { fit = false } = {}) {
    this._selNodes = new Set(nodeIds.filter((id) => this.nodeData.has(id)));
    this._selEdges = new Set(edgeKeys.filter((k) => this.edgeData.has(k)));
    this._sync();
    this._reportSelection();
    if (fit && this._selNodes.size) this._fitAfterLayout(new Set(this._selNodes));
  }
  clearSelection() {
    if (!this._selNodes.size && !this._selEdges.size) return;
    this._selNodes = new Set();
    this._selEdges = new Set();
    this._sync();
    this._reportSelection();
  }
  getSelection() { return { nodes: [...this._selNodes], edges: [...this._selEdges] }; }
  selectionCount() { return this._selNodes.size + this._selEdges.size; }

  // ---- path -------------------------------------------------------------
  showPath(nodes = [], edges = []) {
    this._showingPath = true;
    try { this.merge(nodes, edges); } finally { this._showingPath = false; }
    this._pathNodes = new Set(nodes.map((n) => n.id));
    this._pathEdgeKeys = edges.map(edgeKey);
    this.selectedId = null; this.selectedEdgeKey = null;
    this._sync();
    this._fitAfterLayout(this._pathNodes);
  }
  hasPath() { return !!this._pathNodes; }
  clearPath() {
    if (!this._pathNodes) return;
    this._pathNodes = null;
    this._pathEdgeKeys = null;
    this._sync();
  }

  // ---- colour mode ------------------------------------------------------
  setCommunities(idToCommunity) {
    this._nodeCommunity = idToCommunity instanceof Map ? idToCommunity : new Map(Object.entries(idToCommunity));
    const counts = new Map();
    for (const id of this.nodeData.keys()) {
      const c = this._nodeCommunity.get(id);
      if (c != null) counts.set(c, (counts.get(c) || 0) + 1);
    }
    const ranked = [...counts.entries()].sort((a, b) => b[1] - a[1]);
    this._communityColor = new Map();
    ranked.forEach(([cid], i) => this._communityColor.set(cid, i < COMMUNITY_PALETTE.length ? COMMUNITY_PALETTE[i] : COMMUNITY_OTHER));
    this._colorMode = "community";
    this._restyle();
    return ranked;
  }
  setCategoryColoring() { this._colorMode = "category"; this._restyle(); }
  colorMode() { return this._colorMode; }
  communityOf(id) { return this._nodeCommunity.get(id); }
  communityColorFor(cid) { return this._communityColor.get(cid) || COMMUNITY_OTHER; }

  // ---- camera -----------------------------------------------------------
  // Frame a set of nodes once the layout has stopped moving them.
  _fitAfterLayout(ids) {
    const token = this._layoutToken;
    const step = () => {
      if (token !== this._layoutToken) return; // superseded by a newer layout/clear
      if (this.viva.isRunning()) { setTimeout(step, 80); return; }
      this.fit(500, ids);
    };
    setTimeout(step, 50);
  }

  fit(_duration = 500, onlyIds = null) {
    if (onlyIds && onlyIds.size) {
      // Frame the subset's bounding box (padded) without following afterwards.
      // (Not Viva's zoomTo: it keeps tracking the node every frame and throws
      // once that node is removed from the canvas.)
      const layout = this.viva.layout;
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const id of onlyIds) {
        if (!this.g.getNode(id)) continue;
        const p = layout.getNodePosition(id);
        x0 = Math.min(x0, p.x); x1 = Math.max(x1, p.x); y0 = Math.min(y0, p.y); y1 = Math.max(y1, p.y);
      }
      if (x0 !== Infinity) {
        const spring = (layout.simulator && layout.simulator.springLength()) || 10;
        this._frame(x0, y0, x1, y1, Math.max((x1 - x0) * 0.25, (y1 - y0) * 0.25, spring * 4));
        return;
      }
    }
    this._fitTight();
  }
  zoomIn() { this.view.getCamera().zoomCenterByScaleFactor(0.3, 0, 0); }
  zoomOut() { this.view.getCamera().zoomCenterByScaleFactor(-0.4, 0, 0); }
  focus(id) {
    const node = this.g.getNode(id);
    if (!node) return;
    this.fit(0, new Set([id]));
  }

  // ---- prefs / repaint --------------------------------------------------
  _applyCaptions() {
    const want = !!this.prefs.captions;
    if (want === this._captionsOn) return;
    const labels = this.view.getModule("labels");
    if (!want && labels) labels.dispose();
    if (want && !labels) this.view.use(Viva.labelNodes, { text: (n) => this._labelText(n) });
    this._captionsOn = want;
  }
  applyPrefs() {
    this._applyCaptions();
    this._edges.setShowAllLabels(!!this.prefs.edgeLabels);
  }
  repaint() {
    this._applyCaptions();
    this._restyle();
    this._sync();
  }

  destroy() { this.viva.dispose(); }
}
