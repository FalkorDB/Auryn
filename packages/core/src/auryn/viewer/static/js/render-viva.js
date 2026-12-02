// GraphView on VivaGraphJS 1.0 (alpha) — an alternative renderer to render.js.
//
// Same public surface as the Sigma GraphView, so app.js can swap one for the
// other (`?renderer=viva`). Under the hood:
//   - Auryn's model (nodeData / edgeData) is the source of truth, as in render.js.
//   - An ngraph.graph holds only what is *drawn*: hidden categories are removed
//     from it (VivaGraph has no per-node "hidden" flag / reducer), path and
//     selected nodes are always kept.
//   - Viva.render() owns the frame loop, the force layout (WebGPU from ~2k nodes),
//     labels, hover, drag, box-select, keyboard navigation and camera fitting.
//
// Known gaps vs. Sigma, deliberately left open for this comparison: no edge
// picking (no edge inspector / edge selection), no arrowheads, no edge labels.
// Multiple relationships between the same two nodes draw as one line.

const Viva = window.Viva;

const BACKGROUND = "#0a0c10"; // = --bg in app.css
const COMMUNITY_PALETTE = [
  "#6ea8fe", "#f2a65a", "#5fd0a6", "#e56b8c", "#b990f5", "#56c9d6", "#d9c46a",
  "#8fbf6a", "#ef8b6a", "#7f9cf5", "#d98ad6", "#6ac2b3", "#c98f7a", "#9aa7ff",
];
const COMMUNITY_OTHER = "#5a6270";

export class GraphView {
  constructor(container, opts = {}) {
    if (!Viva) throw new Error("VivaGraph bundle not loaded (js/vendor/vivagraph.min.js)");
    this.kind = "viva";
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
    this.selectedId = null;
    this._pathNodes = null;
    this._colorMode = "category";
    this._nodeCommunity = new Map();
    this._communityColor = new Map();
    this._plainTap = false;

    this.g = Viva.createGraph();
    this.viva = Viva.render(this.g, container, {
      background: BACKGROUND,
      start: "pivot",
      labels: true,
      style: { colorBy: (n) => this._colorKey(n), palette: this._paletteMap() },
    });
    this.view = this.viva.view;
    this._select = this.view.getModule("select");
    this._fitter = this.view.getModule("fit");
    this._captionsOn = true;
    this._wireEvents(container);
  }

  // ---- events -----------------------------------------------------------
  _wireEvents(container) {
    const v = this.view;
    container.addEventListener("contextmenu", (e) => e.preventDefault());
    v.on("tap", (e) => {
      const mod = e.shiftKey || e.metaKey || e.ctrlKey;
      if (e.node) {
        this._plainTap = !mod;
        if (!mod) { this.selectedId = e.node.id; this.onSelect(e.node.id); }
      } else if (!mod) {
        this._plainTap = true;
        const had = this.selectedId;
        this.selectedId = null;
        if (had) this.onSelect(null);
      }
    });
    v.on("doubletap", (e) => {
      if (!e.node) return;
      e.preventDefault(); // no camera zoom: double-click means expand
      this.onExpand(e.node.id);
    });
    v.on("contextmenu", (e) => {
      if (!e.node) return;
      e.preventDefault && e.preventDefault();
      this.selectedId = e.node.id;
      this.onInspect(e.node.id);
    });
    // 'select' fires before the change is kept; report once it has landed.
    v.on("select", () => setTimeout(() => this._reportSelection(), 0));
  }

  _reportSelection() {
    const n = this._select.get().length;
    // A plain click selects one node in Viva; in Auryn that is the single
    // "highlight", not a multi-selection, so don't raise the selection bar for it.
    const multi = this._plainTap && n <= 1 ? 0 : n;
    this._plainTap = false;
    this.onSelectionChanged(multi, 0);
  }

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

  _wanted(id) {
    return this._passesFilter(id)
      || (this._pathNodes && this._pathNodes.has(id))
      || this._select.has(id)
      || (this._forceSel && this._forceSel.has(id));
  }

  // Make the ngraph graph match the visible part of the model.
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
    for (const e of this.edgeData.values()) {
      if (e.from === e.to) continue;
      if (!g.getNode(e.from) || !g.getNode(e.to)) continue;
      if (g.hasLink(e.from, e.to) || g.hasLink(e.to, e.from)) continue;
      g.addLink(e.from, e.to, { type: e.type });
    }
    g.endUpdate();
  }

  _emitCounts() {
    const counts = {};
    for (const n of this.nodeData.values()) counts[n.label] = (counts[n.label] || 0) + 1;
    this.onCountsChanged(this.nodeData.size, this.edgeData.size, counts);
  }

  // ---- data mutation ----------------------------------------------------
  merge(nodes = [], edges = [], { spawn = null } = {}) {
    const before = this.g.getNodesCount();
    let added = 0;
    for (const n of nodes) {
      if (!this.nodeData.has(n.id)) added++;
      this.nodeData.set(n.id, n);
    }
    for (const e of edges) {
      if (!this.nodeData.has(e.from) || !this.nodeData.has(e.to)) continue;
      this.edgeData.set(`${e.from}|${e.type}|${e.to}`, e);
    }
    if (added > 0 && this._pathNodes && !this._showingPath) this.clearPath();
    const had = new Set();
    this.g.forEachNode((node) => { had.add(node.id); });
    this._restyle();
    this._sync();
    // Grow from the spawn node: newcomers start beside it and spring out.
    if (spawn && this.g.getNode(spawn)) {
      const layout = this.viva.layout;
      const p = layout.getNodePosition(spawn);
      for (const n of nodes) {
        if (had.has(n.id) || !this.g.getNode(n.id)) continue;
        layout.setNodePosition(n.id, p.x + (Math.random() - 0.5) * 10, p.y + (Math.random() - 0.5) * 10);
      }
      this.view.invalidate();
    }
    // A fresh load: lay the whole graph out from pivot positions.
    if (before === 0 && this.g.getNodesCount() > 2) this.viva.restart();
    else this.viva.resume();
    this._emitCounts();
    return added;
  }

  setData(nodes, edges) {
    this.clear();
    this.merge(nodes, edges);
  }

  clear() {
    this.nodeData.clear();
    this.edgeData.clear();
    this.selectedId = null;
    this._pathNodes = null;
    this._colorMode = "category";
    this._nodeCommunity = new Map();
    this._communityColor = new Map();
    this._select.clear();
    this.g.clear();
    this.onSelectionChanged(0, 0);
    this._emitCounts();
  }

  hideNode(id) {
    if (!this.nodeData.has(id)) return;
    this.nodeData.delete(id);
    for (const [k, e] of this.edgeData) if (e.from === id || e.to === id) this.edgeData.delete(k);
    if (this.selectedId === id) this.selectedId = null;
    this._sync();
    this._emitCounts();
  }

  removeSelection() {
    const ids = this._select.get().map((n) => n.id);
    this._select.clear();
    for (const id of ids) {
      this.nodeData.delete(id);
      for (const [k, e] of this.edgeData) if (e.from === id || e.to === id) this.edgeData.delete(k);
    }
    this._sync();
    this._emitCounts();
    this.onSelectionChanged(0, 0);
    return { nodes: ids.length, edges: 0 };
  }

  nodeIds() { return [...this.nodeData.keys()]; }
  order() { return this.nodeData.size; }
  hasNode(id) { return this.nodeData.has(id); }
  getNode(id) { return this.nodeData.get(id); }
  getEdge(key) { return this.edgeData.get(key); }
  visibleCount() {
    let n = 0;
    for (const id of this.nodeData.keys()) if (this._passesFilter(id)) n++;
    return n;
  }

  // ---- selection --------------------------------------------------------
  select(id) {
    this.selectedId = id || null;
    this._plainTap = true;
    if (id && this.g.getNode(id)) this._select.set([id]);
    else this._select.clear();
  }
  selectEdge() { /* no edge picking in VivaGraph 1.0-alpha */ }
  toggleSelect(id) {
    if (!this.g.getNode(id)) return;
    const ids = new Set(this._select.get().map((n) => n.id));
    ids.has(id) ? ids.delete(id) : ids.add(id);
    this._select.set(ids);
  }
  addToSelection(nodeIds = []) {
    const ids = new Set(this._select.get().map((n) => n.id));
    for (const id of nodeIds) if (this.nodeData.has(id)) ids.add(id);
    this._forceSel = ids; // selected nodes are drawn even in hidden categories
    this._sync();
    this._select.set(ids);
    this._forceSel = null;
  }
  setSelection(nodeIds = [], _edgeKeys = [], { fit = false } = {}) {
    this._plainTap = false;
    const ids = nodeIds.filter((id) => this.nodeData.has(id));
    this._forceSel = new Set(ids); // drawn even if their category is hidden
    this._sync();
    this._select.set(ids);
    this._forceSel = null;
    if (fit && ids.length) this.fit(650, new Set(ids));
  }
  clearSelection() { this._select.clear(); this._sync(); }
  getSelection() { return { nodes: this._select.get().map((n) => n.id), edges: [] }; }
  selectionCount() { return this._select.get().length; }

  // ---- path -------------------------------------------------------------
  // Path = its nodes merged in and selected (labelled, rest dimmed).
  showPath(nodes = [], edges = []) {
    this._showingPath = true;
    try { this.merge(nodes, edges); } finally { this._showingPath = false; }
    this._pathNodes = new Set(nodes.map((n) => n.id));
    this._sync();
    this._plainTap = false;
    this._select.set([...this._pathNodes]);
    this.fit(650, this._pathNodes);
  }
  hasPath() { return !!this._pathNodes; }
  clearPath() {
    if (!this._pathNodes) return;
    this._pathNodes = null;
    this._select.clear();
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

  // ---- layout -----------------------------------------------------------
  runLayout() { this.viva.resume(); }
  animateLayout() { this.viva.resume(); }
  stopLayout() { this.viva.pause(); }

  // ---- camera -----------------------------------------------------------
  fit(_duration = 500, onlyIds = null) {
    if (onlyIds && onlyIds.size === 1) {
      const node = this.g.getNode([...onlyIds][0]);
      if (node && this._fitter) { this._fitter.zoomTo(node); return; }
    }
    this.viva.fit();
  }
  zoomIn() { this.view.getCamera().zoomCenterByScaleFactor(0.3, 0, 0); }
  zoomOut() { this.view.getCamera().zoomCenterByScaleFactor(-0.4, 0, 0); }
  focus(id) {
    const node = this.g.getNode(id);
    if (!node) return;
    if (this._fitter) this._fitter.zoomTo(node);
    else this.view.reveal(node);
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
  applyPrefs() { this._applyCaptions(); } // edge labels: not supported by VivaGraph
  repaint() {
    this._applyCaptions();
    this._restyle();
    this._sync();
  }

  destroy() { this.viva.dispose(); }
}
