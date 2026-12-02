// GraphView on VivaGraphJS 1.0 (alpha) — an alternative renderer to render.js.
//
// Same public surface — and the same interaction model — as the Sigma GraphView,
// so app.js can swap one for the other (`?renderer=viva`):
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
    this._pinned = null;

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
    this._fitter = this.view.getModule("fit");
    // Viva's select module makes every click a selection; Auryn separates the
    // single highlight from the multi-selection, so selection is ours.
    const sel = this.view.getModule("select");
    if (sel && sel.dispose) sel.dispose();
    this._captionsOn = true;
    this._edges = this.view.use(vivaEdges, {
      canvas: this.viva.canvas,
      labelOf: (link) => (link.data && link.data.types ? link.data.types.join(" · ") : ""),
      onTap: (link, e) => {
        const key = this._keyOf(link);
        if (!key) return;
        if (isMod(e)) this.toggleSelectEdge(key);
        else this.selectEdge(key);
      },
      onContextMenu: (link) => {
        const key = this._keyOf(link);
        if (!key) return;
        this.selectEdge(key);
        this.onInspectEdge(key);
      },
    });
    this._edges.setShowAllLabels(!!this.prefs.edgeLabels);
    this.view.use(this._lassoModule());
    this._wireEvents(container);
  }

  // ---- events -----------------------------------------------------------
  _wireEvents(container) {
    const v = this.view;
    container.addEventListener("contextmenu", (e) => e.preventDefault());
    v.on("tap", (e) => {
      if (e.button !== 0) return;
      if (e.node) {
        if (isMod(e)) this.toggleSelect(e.node.id);
        else { this.select(e.node.id); this.onSelect(e.node.id); }
        return;
      }
      if (isMod(e)) return; // the tail of a lasso, or a deliberate add: keep the selection
      // A click on an edge isn't a click on empty space: the edges module takes it.
      if (this._edges.pickEdge(e.x, e.y)) return;
      const had = this.selectedId || this.selectedEdgeKey;
      this.selectedId = null;
      this.selectedEdgeKey = null;
      if (this._selNodes.size || this._selEdges.size) this.clearSelection();
      else this._applyHighlight();
      if (had) this.onSelect(null);
    });
    v.on("doubletap", (e) => {
      if (!e.node) return;
      e.preventDefault(); // no camera zoom: double-click means expand
      this.onExpand(e.node.id);
    });
    v.on("contextmenu", (e) => {
      if (!e.node) return;
      e.preventDefault && e.preventDefault();
      this.select(e.node.id);
      this.onInspect(e.node.id);
    });
  }

  // Ctrl/⌘-drag on empty canvas draws a lasso (as in the Sigma view). Shift extends.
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

  // ---- highlight & selection flags ---------------------------------------
  // The view's SELECTED flag shows: the multi-selection, the single highlight,
  // and a shown path. Viva lights their links and dims the rest while any is set.
  _applyHighlight() {
    const want = new Set(this._selNodes);
    if (this.selectedId) want.add(this.selectedId);
    if (this._pathNodes) for (const id of this._pathNodes) want.add(id);
    const f = this.view.flags;
    for (const id of f.ids(SELECTED)) if (!want.has(id)) f.set(id, SELECTED, false);
    for (const id of want) if (this.g.getNode(id)) f.set(id, SELECTED, true);
    this._updateEdgeHighlight();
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
    for (const id of drop) g.removeNode(id);
    for (const [id, n] of this.nodeData) {
      if (!this._wanted(id) || g.getNode(id)) continue;
      g.addNode(id, { label: n.name, category: n.label });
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
      if (!cur.keys || cur.keys.length !== d.keys.length) {
        link.data = { types: d.types, keys: d.keys };
        relabel = true;
      }
      want.delete(pk);
    });
    for (const link of stale) g.removeLink(link);
    for (const d of want.values()) g.addLink(d.from, d.to, { types: d.types, keys: d.keys });
    g.endUpdate();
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
      if (fresh && this._fitter) this._fitter.fit();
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
    // The camera eases after the drawing while it polishes and can lag behind
    // a drawing that is still spreading out: frame the final shape once, then
    // hand the camera back to the user.
    this._fitter.fit();
    setTimeout(() => { if (token === this._layoutToken && this._fitter) this._fitter.follow(false); }, 700);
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
    this.nodeData.delete(id);
    this._dropEdgesOf(id);
    if (this.selectedId === id) this.selectedId = null;
    const wasSel = this._selNodes.delete(id);
    this._sync();
    if (wasSel) this._reportSelection();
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
      if (this.viva.isRunning() && token === this._layoutToken) { setTimeout(step, 80); return; }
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
        const pad = Math.max((x1 - x0) * 0.25, (y1 - y0) * 0.25, spring * 4);
        if (this._fitter) this._fitter.follow(false);
        this.viva.scene.setViewBox({ left: x0 - pad, top: y0 - pad, right: x1 + pad, bottom: y1 + pad });
        return;
      }
    }
    this.viva.fit();
    // Fit once; don't keep re-framing as the canvas changes later.
    setTimeout(() => { if (this._fitter && !this.viva.isRunning()) this._fitter.follow(false); }, 700);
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
    if (want && !labels) this.view.use(Viva.labelNodes);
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
