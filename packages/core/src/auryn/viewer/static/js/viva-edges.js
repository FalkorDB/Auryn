// Edge features for the VivaGraph view: arrowheads, edge picking (hover / click /
// right-click), highlighted edges and edge labels. VivaGraph 1.0-alpha draws links
// as plain lines and only picks nodes; this module adds the rest through the
// view's own module API (ctx.addLayer / ctx.input / ctx.onFrame).
//
// Performance budget — the point of switching renderers is a smooth view, so:
//   * Arrowheads are one instanced GPU pass that reads node positions from the
//     view's positions texture (the same texture its link shader reads). The CPU
//     touches arrows only when the graph's structure changes (rows/sizes buffer).
//   * Picking runs only on pointer events (hover is coalesced to one pick per
//     frame). Small graphs are scanned on the CPU; large ones are picked on the
//     GPU: edges are drawn as wide id-coloured quads into a 1×1 framebuffer
//     centred on the pointer, depth = distance from the line so the nearest edge
//     wins, and one pixel is read back. Constant CPU cost at any size, and it
//     picks exactly what was drawn, even while the layout moves.
//   * Highlights and labels cover a handful of edges (hover, selection, path,
//     capped "relationship labels"), so their per-frame cost is tiny; which
//     edges get a label in "show all" mode is re-chosen on a throttle.

const ARROW_VERTEX = `
  precision highp float;
  uniform highp sampler2D positions;
  uniform vec2 positionsSize;
  uniform mat4 modelViewProjection;
  uniform vec2 resolution;
  uniform float minSize;
  uniform float baseSize;
  uniform vec2 pointedSize;
  uniform vec2 selectedSize;
  uniform vec2 ringSize;
  uniform float dimAlpha;
  uniform float litAlpha;
  uniform vec4 color;
  uniform vec4 litColor;
  uniform float useFlags;   // 1: dim/light by node flags like links do; 0: fixed color
  uniform float arrowLen;   // device pixels
  uniform float lineWidth;  // device pixels; 0 = arrowheads only
  uniform float mode;       // 0 arrowhead, 1 line (trimmed to the node rims)

  attribute vec2 point;     // geometry of one instance
  attribute vec2 ends;      // rows of source and target
  attribute vec2 sizes;     // node sizes (scene units) of source and target

  varying vec4 vColor;
  varying float vAcross;

  const vec4 NOWHERE = vec4(0.0, 0.0, 2.0, 1.0);

  vec4 positionOf(float row) {
    float y = floor(row / positionsSize.x);
    float x = row - y * positionsSize.x;
    return texture2D(positions, vec2((x + 0.5) / positionsSize.x, (y + 0.5) / positionsSize.y));
  }
  float hasFlag(float flags, float bit) { return mod(floor(flags / bit + 0.5 / bit), 2.0); }
  float isPointed(float f) { return max(hasFlag(f, 1.0), max(hasFlag(f, 4.0), hasFlag(f, 8.0))); }

  // Radius in device pixels of a node as the view's node shader draws it (minus nodeRoom).
  float radiusPx(float size, float flags, float scale) {
    float d = max(size, minSize * sqrt(max(size / baseSize, 1.0)) / scale);
    float ring = 0.0;
    if (hasFlag(flags, 2.0) > 0.5) { d = max(d * selectedSize.x, selectedSize.y / scale); ring = 1.0; }
    if (isPointed(flags) > 0.5) { d = max(d * pointedSize.x, pointedSize.y / scale); ring = 1.0; }
    return 0.5 * d * scale + ring * (ringSize.x + ringSize.y);
  }

  void main() {
    vec4 a = positionOf(ends.x);
    vec4 b = positionOf(ends.y);
    vec4 c0 = modelViewProjection * vec4(a.xyz, 1.0);
    vec4 c1 = modelViewProjection * vec4(b.xyz, 1.0);
    if (c0.w <= 0.0 || c1.w <= 0.0) { gl_Position = NOWHERE; return; }
    vec2 s0 = resolution * (0.5 * c0.xy / c0.w + 0.5);
    vec2 s1 = resolution * (0.5 * c1.xy / c1.w + 0.5);
    vec2 d = s1 - s0;
    float len = length(d);
    if (len < 1e-3) { gl_Position = NOWHERE; return; }
    vec2 dir = d / len;
    vec2 perp = vec2(-dir.y, dir.x);
    float k = 0.5 * resolution.y * length(vec3(modelViewProjection[0][1], modelViewProjection[1][1], modelViewProjection[2][1]));
    float r0 = radiusPx(sizes.x, a.w, k / c0.w);
    float r1 = radiusPx(sizes.y, b.w, k / c1.w);
    float room = len - r0 - r1;
    // Level of detail: an arrow needs room on its edge, so short (zoomed-out) edges fade theirs
    float fade = mode < 0.5 ? smoothstep(arrowLen * 1.2, arrowLen * 3.0, room) : step(1.0, room);
    if (fade <= 0.0) { gl_Position = NOWHERE; return; }

    vec4 c = color;
    if (useFlags > 0.5) {
      float lit = max(max(isPointed(a.w), hasFlag(a.w, 2.0)), max(isPointed(b.w), hasFlag(b.w, 2.0)));
      if (lit > 0.5) { c.rgb = litColor.a > 0.0 ? litColor.rgb : c.rgb; c.a = max(c.a, litAlpha); }
      else c.a *= dimAlpha;
    }
    vColor = vec4(c.rgb, c.a * fade);

    vec2 tip = s1 - dir * (r1 + 1.0);
    vec2 pt;
    if (mode < 0.5) {
      // Arrows scale with the node they point at: small when zoomed out, arrowLen at most
      float len = clamp(r1 * 1.6, arrowLen * 0.45, arrowLen);
      // point.x: 0 at the tip, -1 at the base; point.y: -0.5..0.5 across
      pt = tip + dir * point.x * len + perp * point.y * len * 0.9;
      vAcross = 0.0;
    } else {
      // a quad from the source rim to the arrow's base; point.x across, point.y along
      vec2 p0 = s0 + dir * r0;
      vec2 p1 = tip - dir * arrowLen * 0.8;
      float across = (lineWidth + 1.0) * point.x;
      pt = mix(p0, p1, point.y) + perp * across;
      vAcross = across;
    }
    float w = mix(c0.w, c1.w, mode < 0.5 ? 1.0 : point.y);
    float z = mix(c0.z / c0.w, c1.z / c1.w, mode < 0.5 ? 1.0 : point.y);
    gl_Position = vec4(w * (2.0 * pt / resolution - 1.0), z * w, w);
  }`;

const ARROW_FRAGMENT = `
  precision highp float;
  uniform float lineWidth;
  uniform float mode;
  varying vec4 vColor;
  varying float vAcross;
  void main() {
    float coverage = mode < 0.5 ? 1.0 : clamp(0.5 * lineWidth + 0.5 - abs(vAcross), 0.0, 1.0);
    gl_FragColor = vec4(vColor.rgb, vColor.a * coverage);
  }`;

const ARROW_GEOMETRY = new Float32Array([0, 0, -1, 0.5, -1, -0.5]);
const LINE_GEOMETRY = new Float32Array([-0.5, 0, -0.5, 1, 0.5, 1, -0.5, 0, 0.5, 1, 0.5, 0]);
const UNIFORMS = [
  "positions", "positionsSize", "modelViewProjection", "resolution", "minSize", "baseSize",
  "pointedSize", "selectedSize", "ringSize", "dimAlpha", "litAlpha", "color", "litColor",
  "useFlags", "arrowLen", "lineWidth", "mode",
];
const ATTRIBUTES = ["point", "ends", "sizes"];

const GPU_PICK_FROM = 4000; // edges; below this the CPU scan is cheaper than a GPU round trip

const PICK_VERTEX = `
  precision highp float;
  uniform highp sampler2D positions;
  uniform vec2 positionsSize;
  uniform mat4 modelViewProjection;
  uniform vec2 resolution;
  uniform vec2 pickPx;      // the pointer, device px, GL orientation (y up)
  uniform float reach;      // half-width of the pick band, device px
  uniform float minSize;
  uniform float baseSize;
  uniform vec2 pointedSize;
  uniform vec2 selectedSize;
  uniform vec2 ringSize;
  attribute vec2 point;     // x across: -1, 0 (on the line), 1; y along: 0..1
  attribute vec2 ends;
  attribute vec2 sizes;
  attribute vec3 pid;       // edge id + 1, as three bytes
  varying vec3 vId;
  const vec4 NOWHERE = vec4(0.0, 0.0, 2.0, 1.0);
  vec4 positionOf(float row) {
    float y = floor(row / positionsSize.x);
    float x = row - y * positionsSize.x;
    return texture2D(positions, vec2((x + 0.5) / positionsSize.x, (y + 0.5) / positionsSize.y));
  }
  float hasFlag(float flags, float bit) { return mod(floor(flags / bit + 0.5 / bit), 2.0); }
  float isPointed(float f) { return max(hasFlag(f, 1.0), max(hasFlag(f, 4.0), hasFlag(f, 8.0))); }
  float radiusPx(float size, float flags, float scale) {
    float d = max(size, minSize * sqrt(max(size / baseSize, 1.0)) / scale);
    float ring = 0.0;
    if (hasFlag(flags, 2.0) > 0.5) { d = max(d * selectedSize.x, selectedSize.y / scale); ring = 1.0; }
    if (isPointed(flags) > 0.5) { d = max(d * pointedSize.x, pointedSize.y / scale); ring = 1.0; }
    return 0.5 * d * scale + ring * (ringSize.x + ringSize.y);
  }
  void main() {
    vec4 a = positionOf(ends.x);
    vec4 b = positionOf(ends.y);
    vec4 c0 = modelViewProjection * vec4(a.xyz, 1.0);
    vec4 c1 = modelViewProjection * vec4(b.xyz, 1.0);
    if (c0.w <= 0.0 || c1.w <= 0.0) { gl_Position = NOWHERE; return; }
    vec2 s0 = resolution * (0.5 * c0.xy / c0.w + 0.5);
    vec2 s1 = resolution * (0.5 * c1.xy / c1.w + 0.5);
    vec2 d = s1 - s0;
    float len = length(d);
    if (len < 1e-3) { gl_Position = NOWHERE; return; }
    vec2 dir = d / len;
    vec2 perp = vec2(-dir.y, dir.x);
    float k = 0.5 * resolution.y * length(vec3(modelViewProjection[0][1], modelViewProjection[1][1], modelViewProjection[2][1]));
    float r0 = radiusPx(sizes.x, a.w, k / c0.w);
    float r1 = radiusPx(sizes.y, b.w, k / c1.w);
    if (len - r0 - r1 <= 1.0) { gl_Position = NOWHERE; return; }
    vec2 pt = mix(s0 + dir * r0, s1 - dir * r1, point.y) + perp * (reach * point.x);
    // A 1x1 viewport centred on the pointer: one device pixel spans 2 NDC units.
    vec2 ndc = 2.0 * (pt - pickPx);
    gl_Position = vec4(ndc, abs(point.x) * 2.0 - 1.0, 1.0);
    vId = pid;
  }`;

const PICK_FRAGMENT = `
  precision highp float;
  varying vec3 vId;
  void main() { gl_FragColor = vec4(vId, 1.0); }`;

// The wide quad, split along its centre line so depth (= distance) is 0 there, 1 at the sides.
const PICK_GEOMETRY = new Float32Array([
  -1, 0, 0, 0, 0, 1,   -1, 0, 0, 1, -1, 1,
  0, 0, 1, 0, 1, 1,    0, 0, 1, 1, 0, 1,
]);
const PICK_UNIFORMS = [
  "positions", "positionsSize", "modelViewProjection", "resolution", "pickPx", "reach",
  "minSize", "baseSize", "pointedSize", "selectedSize", "ringSize",
];
const LABEL_PICK_MS = 200;
const LABEL_CAP = 120;    // "relationship labels" on: at most this many at once
const LABEL_FONT_PX = 11;

function hexToVec4(hex, alpha = 1) {
  const n = parseInt(hex.replace("#", ""), 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, alpha];
}

function compile(gl, type, src) {
  const s = gl.createShader(type);
  gl.shaderSource(s, src);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
    const log = gl.getShaderInfoLog(s);
    gl.deleteShader(s);
    throw new Error("viva-edges shader: " + log);
  }
  return s;
}

function createProgram(gl, vsrc = ARROW_VERTEX, fsrc = ARROW_FRAGMENT, attrs = ATTRIBUTES, uniforms = UNIFORMS) {
  const p = gl.createProgram();
  const vs = compile(gl, gl.VERTEX_SHADER, vsrc);
  const fs = compile(gl, gl.FRAGMENT_SHADER, fsrc);
  gl.attachShader(p, vs); gl.attachShader(p, fs);
  attrs.forEach((name, i) => gl.bindAttribLocation(p, i, name));
  gl.linkProgram(p);
  gl.deleteShader(vs); gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error("viva-edges link: " + gl.getProgramInfoLog(p));
  const u = {};
  for (const name of uniforms) u[name] = gl.getUniformLocation(p, name);
  return { program: p, u };
}

function degreeOf(node) {
  const l = node && node.links;
  if (!l) return 0;
  return l.size !== undefined ? l.size : l.length;
}

// Squared distance from point p to segment ab, all in scene units.
function segDist2(px, py, ax, ay, bx, by) {
  const dx = bx - ax, dy = by - ay;
  const L = dx * dx + dy * dy;
  let t = L > 0 ? ((px - ax) * dx + (py - ay) * dy) / L : 0;
  t = t < 0 ? 0 : t > 1 ? 1 : t;
  const qx = ax + t * dx - px, qy = ay + t * dy - py;
  return qx * qx + qy * qy;
}

export const vivaEdges = {
  name: "edges",
  /**
   * options:
   *   arrowColor, highlightColor, selectedColor, pathColor   ('#rrggbb')
   *   labelOf(link) -> string          text for an edge label
   *   onHover(link|null), onTap(link, event), onContextMenu(link, event)
   *   reach                            pick distance in CSS px (6)
   *   canvas                           the view's canvas (labels overlay sits on top of it)
   */
  attach(ctx, options = {}) {
    const gl = ctx.gl, inst = ctx.instancing;
    const opts = Object.assign({
      arrowColor: "#8c97ad", highlightColor: "#7290c8", selectedColor: "#ffc24b", pathColor: "#7290c8",
      labelOf: (link) => (link.data && link.data.type) || "", reach: 6,
    }, options);

    const prog = createProgram(gl);
    const arrowGeo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, arrowGeo);
    gl.bufferData(gl.ARRAY_BUFFER, ARROW_GEOMETRY, gl.STATIC_DRAW);
    const lineGeo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, lineGeo);
    gl.bufferData(gl.ARRAY_BUFFER, LINE_GEOMETRY, gl.STATIC_DRAW);

    // All-edges instance data (arrows): rebuilt on structure change only.
    // `inst[i]` is the link drawn as instance i (fill() skips links without rows).
    const all = { ends: gl.createBuffer(), sizes: gl.createBuffer(), pid: gl.createBuffer(), count: 0, links: [], inst: [] };
    // Highlight groups: small, rebuilt when the highlight set changes.
    const groups = {
      // edges in focus (hovered/clicked node's neighbourhood, between selected nodes)
      focus: { links: [], color: hexToVec4(opts.highlightColor, 1), width: 2.4, ends: gl.createBuffer(), sizes: gl.createBuffer(), count: 0 },
      path: { links: [], color: hexToVec4(opts.pathColor, 0.95), width: 3, ends: gl.createBuffer(), sizes: gl.createBuffer(), count: 0 },
      selected: { links: [], color: hexToVec4(opts.selectedColor, 0.95), width: 3, ends: gl.createBuffer(), sizes: gl.createBuffer(), count: 0 },
      hover: { links: [], color: hexToVec4(opts.highlightColor, 1), width: 2.5, ends: gl.createBuffer(), sizes: gl.createBuffer(), count: 0 },
    };
    const arrowColor = hexToVec4(opts.arrowColor, 0.6);
    // While something is in focus, arrows outside it recede with their lines.
    const dimArrowColor = hexToVec4(opts.dimColor || "#171b23", 1);
    let focusOn = false;
    // Arrows take the links' ink: the style module thins link alpha where the drawing
    // crowds (a 100k-edge hairball gets ~1/255), so arrows thin out with their lines.
    const arrowAlpha = () => {
      const style = ctx.view.getModule && ctx.view.getModule("style");
      const a = style && style.linkAlpha ? style.linkAlpha() : 0.4;
      return Math.min(0.6, Math.max(0.0, a * 1.6));
    };
    let arrowsOn = true;
    let structureDirty = true;
    let groupsDirty = true;

    // ---- instance buffers ------------------------------------------------
    const unit = () => {
      const s = ctx.layout && ctx.layout.simulator && ctx.layout.simulator.springLength();
      return s > 0 && s !== 10 ? s / 10 : 1;
    };
    const sizeOf = (node, u) => { const k = degreeOf(node); return u * (k <= 1 ? 0.5 : 0.5 * Math.sqrt(k)); };
    const rowOf = (id) => { const b = ctx.layout && ctx.layout.getBody(id); return b ? b.index : -1; };

    function fill(target, links) {
      const u = unit();
      const ends = new Float32Array(links.length * 2);
      const sizes = new Float32Array(links.length * 2);
      let n = 0;
      if (target.inst) target.inst = [];
      for (const link of links) {
        const r0 = rowOf(link.fromId), r1 = rowOf(link.toId);
        if (r0 < 0 || r1 < 0 || r0 === r1) continue;
        if (target.inst) target.inst.push(link);
        ends[n * 2] = r0; ends[n * 2 + 1] = r1;
        sizes[n * 2] = sizeOf(ctx.graph.getNode(link.fromId), u);
        sizes[n * 2 + 1] = sizeOf(ctx.graph.getNode(link.toId), u);
        n++;
      }
      gl.bindBuffer(gl.ARRAY_BUFFER, target.ends);
      gl.bufferData(gl.ARRAY_BUFFER, ends.subarray(0, n * 2), gl.DYNAMIC_DRAW);
      gl.bindBuffer(gl.ARRAY_BUFFER, target.sizes);
      gl.bufferData(gl.ARRAY_BUFFER, sizes.subarray(0, n * 2), gl.DYNAMIC_DRAW);
      target.count = n;
      return n;
    }

    function rebuildAll() {
      const links = [];
      ctx.graph.forEachLink((l) => { links.push(l); });
      all.links = links;
      const n = fill(all, links);
      // pick ids: instance i -> i + 1 (0 = nothing), as RGB bytes
      const pid = new Uint8Array(n * 3);
      for (let i = 0; i < n; i++) {
        const id = i + 1;
        pid[i * 3] = id & 255; pid[i * 3 + 1] = (id >> 8) & 255; pid[i * 3 + 2] = (id >> 16) & 255;
      }
      gl.bindBuffer(gl.ARRAY_BUFFER, all.pid);
      gl.bufferData(gl.ARRAY_BUFFER, pid, gl.DYNAMIC_DRAW);
      structureDirty = false;
      groupsDirty = true;
    }
    function rebuildGroups() {
      for (const g of Object.values(groups)) {
        g.links = g.links.filter((l) => ctx.graph.getLink(l.fromId, l.toId));
        fill(g, g.links);
      }
      groupsDirty = false;
    }

    // ---- drawing -----------------------------------------------------------
    function drawPass(frame, buf, count, geo, verts, mode, color, useFlags, arrowLen, lineWidth) {
      if (!count) return;
      const u = prog.u, st = frame.style;
      gl.uniform1f(u.mode, mode);
      gl.uniform4fv(u.color, color);
      gl.uniform1f(u.useFlags, useFlags);
      gl.uniform1f(u.arrowLen, arrowLen);
      gl.uniform1f(u.lineWidth, lineWidth);
      gl.uniform1f(u.dimAlpha, useFlags ? st.dimAlpha : 1);
      gl.bindBuffer(gl.ARRAY_BUFFER, geo);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      inst.vertexAttribDivisorANGLE(0, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf.ends);
      gl.enableVertexAttribArray(1);
      gl.vertexAttribPointer(1, 2, gl.FLOAT, false, 0, 0);
      inst.vertexAttribDivisorANGLE(1, 1);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf.sizes);
      gl.enableVertexAttribArray(2);
      gl.vertexAttribPointer(2, 2, gl.FLOAT, false, 0, 0);
      inst.vertexAttribDivisorANGLE(2, 1);
      inst.drawArraysInstancedANGLE(gl.TRIANGLES, 0, verts, count);
    }

    ctx.addLayer({
      order: -10, // before labels, so node captions stay on top
      draw(frame) {
        if (structureDirty) rebuildAll();
        if (groupsDirty) rebuildGroups();
        const pos = frame.positions;
        if (!pos || !pos.texture) return;
        const u = prog.u, st = frame.style, dc = frame.drawContext;
        const ratio = dc.pixelRatio || 1;
        // What the picker needs to see exactly this frame
        last.positions = pos; last.style = st; last.width = dc.width; last.height = dc.height;
        last.mvp.set(frame.mvp);
        gl.useProgram(prog.program);
        gl.uniformMatrix4fv(u.modelViewProjection, false, frame.mvp);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, pos.texture);
        gl.uniform1i(u.positions, 0);
        gl.uniform2f(u.positionsSize, pos.width, pos.rows);
        gl.uniform2f(u.resolution, dc.width, dc.height);
        gl.uniform1f(u.minSize, st.minSize || 0);
        gl.uniform1f(u.baseSize, st.baseSize || 1);
        gl.uniform2fv(u.pointedSize, st.pointedSize);
        gl.uniform2fv(u.selectedSize, st.selectedSize);
        gl.uniform2fv(u.ringSize, st.ringSize);
        gl.uniform1f(u.litAlpha, Math.max(0.85, st.litAlpha || 0));
        gl.uniform4fv(u.litColor, st.litColor);

        if (arrowsOn) {
          if (focusOn) drawPass(frame, all, all.count, arrowGeo, 3, 0, dimArrowColor, 0, 7 * ratio, 0);
          else {
            arrowColor[3] = arrowAlpha();
            drawPass(frame, all, all.count, arrowGeo, 3, 0, arrowColor, 0, 7 * ratio, 0);
          }
        }
        for (const key of ["focus", "path", "selected", "hover"]) {
          const g = groups[key];
          if (!g.count) continue;
          drawPass(frame, g, g.count, lineGeo, 6, 1, g.color, 0, 9 * ratio, g.width * ratio);
          drawPass(frame, g, g.count, arrowGeo, 3, 0, g.color, 0, 9 * ratio, 0);
        }
        for (let i = 0; i < 3; i++) { inst.vertexAttribDivisorANGLE(i, 0); gl.disableVertexAttribArray(i); }
      },
      dispose() {
        [arrowGeo, lineGeo, pickGeo, all.ends, all.sizes, all.pid].forEach((b) => gl.deleteBuffer(b));
        if (pickFbo) { gl.deleteFramebuffer(pickFbo.fb); gl.deleteTexture(pickFbo.tex); gl.deleteRenderbuffer(pickFbo.depth); }
        gl.deleteProgram(pickProg.program);
        for (const g of Object.values(groups)) { gl.deleteBuffer(g.ends); gl.deleteBuffer(g.sizes); }
        gl.deleteProgram(prog.program);
      },
    });

    // ---- picking -----------------------------------------------------------
    const last = { positions: null, style: null, width: 0, height: 0, mvp: new Float32Array(16) };
    const pickProg = createProgram(gl, PICK_VERTEX, PICK_FRAGMENT, ["point", "ends", "sizes", "pid"], PICK_UNIFORMS);
    const pickGeo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, pickGeo);
    gl.bufferData(gl.ARRAY_BUFFER, PICK_GEOMETRY, gl.STATIC_DRAW);
    let pickFbo = null;
    const pixel = new Uint8Array(4);

    function ensurePickFbo() {
      if (pickFbo) return pickFbo;
      const fb = gl.createFramebuffer();
      const tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      const depth = gl.createRenderbuffer();
      gl.bindRenderbuffer(gl.RENDERBUFFER, depth);
      gl.renderbufferStorage(gl.RENDERBUFFER, gl.DEPTH_COMPONENT16, 1, 1);
      gl.bindFramebuffer(gl.FRAMEBUFFER, fb);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
      gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.RENDERBUFFER, depth);
      pickFbo = { fb, tex, depth };
      return pickFbo;
    }

    // GPU pick: draw every edge as a (2·reach)-wide band into a 1×1 target centred
    // on the pointer; depth = distance from the line, so the nearest edge wins.
    function pickGPU(x, y) {
      if (!last.positions || !last.positions.texture || !all.count || !canvas) return null;
      const cssW = canvas.clientWidth || 1;
      const ratio = last.width / cssW;
      const px = x * ratio, py = last.height - y * ratio;
      // save the GL state the view relies on
      const prevFb = gl.getParameter(gl.FRAMEBUFFER_BINDING);
      const prevViewport = gl.getParameter(gl.VIEWPORT);
      const prevProgram = gl.getParameter(gl.CURRENT_PROGRAM);
      const prevClear = gl.getParameter(gl.COLOR_CLEAR_VALUE);
      const blend = gl.isEnabled(gl.BLEND), depthTest = gl.isEnabled(gl.DEPTH_TEST);
      const depthMask = gl.getParameter(gl.DEPTH_WRITEMASK);
      const depthFunc = gl.getParameter(gl.DEPTH_FUNC);

      const f = ensurePickFbo();
      gl.bindFramebuffer(gl.FRAMEBUFFER, f.fb);
      gl.viewport(0, 0, 1, 1);
      gl.disable(gl.BLEND);
      gl.enable(gl.DEPTH_TEST);
      gl.depthFunc(gl.LESS);
      gl.depthMask(true);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

      const u = pickProg.u, st = last.style;
      gl.useProgram(pickProg.program);
      gl.uniformMatrix4fv(u.modelViewProjection, false, last.mvp);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, last.positions.texture);
      gl.uniform1i(u.positions, 0);
      gl.uniform2f(u.positionsSize, last.positions.width, last.positions.rows);
      gl.uniform2f(u.resolution, last.width, last.height);
      gl.uniform2f(u.pickPx, px, py);
      gl.uniform1f(u.reach, opts.reach * ratio);
      gl.uniform1f(u.minSize, st.minSize || 0);
      gl.uniform1f(u.baseSize, st.baseSize || 1);
      gl.uniform2fv(u.pointedSize, st.pointedSize);
      gl.uniform2fv(u.selectedSize, st.selectedSize);
      gl.uniform2fv(u.ringSize, st.ringSize);
      const bind = (loc, buf, size, type, norm, div) => {
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.enableVertexAttribArray(loc);
        gl.vertexAttribPointer(loc, size, type, norm, 0, 0);
        inst.vertexAttribDivisorANGLE(loc, div);
      };
      bind(0, pickGeo, 2, gl.FLOAT, false, 0);
      bind(1, all.ends, 2, gl.FLOAT, false, 1);
      bind(2, all.sizes, 2, gl.FLOAT, false, 1);
      bind(3, all.pid, 3, gl.UNSIGNED_BYTE, true, 1);
      inst.drawArraysInstancedANGLE(gl.TRIANGLES, 0, 12, all.count);
      gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixel);
      for (let i = 0; i < 4; i++) { inst.vertexAttribDivisorANGLE(i, 0); gl.disableVertexAttribArray(i); }

      // restore
      gl.bindFramebuffer(gl.FRAMEBUFFER, prevFb);
      gl.viewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
      gl.useProgram(prevProgram);
      gl.clearColor(prevClear[0], prevClear[1], prevClear[2], prevClear[3]);
      if (blend) gl.enable(gl.BLEND);
      if (!depthTest) gl.disable(gl.DEPTH_TEST);
      gl.depthMask(depthMask);
      gl.depthFunc(depthFunc);

      const id = pixel[0] | (pixel[1] << 8) | (pixel[2] << 16);
      return id > 0 ? all.inst[id - 1] || null : null;
    }

    function posOf(id, out) {
      const p = ctx.layout.getNodePosition(id);
      out[0] = p.x; out[1] = p.y;
      return out;
    }

    // CPU pick for small graphs: scan every edge in scene space.
    function pickCPU(x, y) {
      const p = ctx.fromScreen(x, y);
      if (!p) return null;
      const s = ctx.toScreen(p[0], p[1], 0);
      if (!s || !(s.scale > 0)) return null;
      const tol = opts.reach / s.scale;
      const a = [0, 0], b = [0, 0];
      let best = null, bestD = tol * tol;
      for (const l of all.links) {
        posOf(l.fromId, a); posOf(l.toId, b);
        const d = segDist2(p[0], p[1], a[0], a[1], b[0], b[1]);
        if (d <= bestD) { bestD = d; best = l; }
      }
      return best;
    }

    /** The edge under canvas point (x, y) in CSS px, or null. Nodes win: call only off-node. */
    function pickEdge(x, y) {
      if (structureDirty || !all.links.length) return null;
      return all.links.length < GPU_PICK_FROM ? pickCPU(x, y) : pickGPU(x, y);
    }

    let hovered = null;
    let hoverRAF = 0, hoverPoint = null;
    function setHover(link) {
      if (link === hovered) return;
      hovered = link;
      groups.hover.links = link ? [link] : [];
      groupsDirty = true;
      ctx.setCursor(link ? "pointer" : null, 1);
      if (opts.onHover) opts.onHover(link);
      redraw();
    }
    function onHoverFrame() {
      hoverRAF = 0;
      const pt = hoverPoint;
      if (!pt || ctx.input.dragging && ctx.input.dragging()) { setHover(null); return; }
      const hit = ctx.pick(pt.x, pt.y, { pointerType: pt.pointerType });
      setHover(hit ? null : pickEdge(pt.x, pt.y));
    }

    ctx.input.add({
      name: "edges",
      priority: 20, // before select (30): a tap on an edge must not clear the node selection twice
      hover(point) {
        hoverPoint = point;
        if (!hoverRAF) hoverRAF = requestAnimationFrame(onHoverFrame); // coalesce to one pick per frame
      },
      tap(e) {
        if (e.node || e.button !== 0) return false;
        const link = pickEdge(e.x, e.y);
        if (!link) return false;
        if (opts.onTap) opts.onTap(link, e);
        return true; // don't let select treat it as a background tap
      },
      contextmenu(e) {
        if (e.node) return false;
        const link = pickEdge(e.x, e.y);
        if (!link) return false;
        if (opts.onContextMenu) opts.onContextMenu(link, e);
        return true;
      },
    });

    // ---- labels (2D overlay) ----------------------------------------------
    const canvas = opts.canvas || null; // the view's WebGL canvas (Viva.render() returns it)
    const host = canvas && canvas.parentElement;
    const overlay = document.createElement("canvas");
    overlay.style.cssText = "position:absolute;left:0;top:0;pointer-events:none;";
    if (host) {
      if (getComputedStyle(host).position === "static") host.style.position = "relative";
      host.appendChild(overlay);
    }
    const g2 = overlay.getContext("2d");
    let showAll = false;
    let chosen = [];           // links labelled in show-all mode
    let chosenAt = 0;
    let labelText = new Map(); // link -> text cache
    let overlayEmpty = true;

    function textOf(link) {
      let t = labelText.get(link);
      if (t === undefined) { t = opts.labelOf(link) || ""; labelText.set(link, t); }
      return t;
    }

    function chooseAll(proj) {
      // Longest on-screen edges first: those have room for text and read as structure.
      const cand = [];
      const W = overlay.clientWidth, H = overlay.clientHeight;
      for (const l of all.links) {
        const a = proj(l.fromId), b = proj(l.toId);
        if (!a || !b) continue;
        const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
        if (mx < 0 || my < 0 || mx > W || my > H) continue;
        const len = Math.hypot(b.x - a.x, b.y - a.y);
        if (len < 60) continue;
        cand.push([len, l]);
      }
      cand.sort((x, y) => y[0] - x[0]);
      chosen = cand.slice(0, LABEL_CAP * 2).map((c) => c[1]);
      chosenAt = performance.now();
    }

    function drawLabels() {
      const dpr = window.devicePixelRatio || 1;
      const W = canvas ? canvas.clientWidth : 0, H = canvas ? canvas.clientHeight : 0;
      if (overlay.width !== Math.round(W * dpr) || overlay.height !== Math.round(H * dpr)) {
        overlay.width = Math.round(W * dpr); overlay.height = Math.round(H * dpr);
        overlay.style.width = W + "px"; overlay.style.height = H + "px";
      }
      const lists = [groups.hover.links, groups.path.links];
      const want = lists.some((l) => l.length) || showAll;
      if (!want && overlayEmpty) return; // nothing drawn, nothing to draw: skip the clear
      g2.setTransform(1, 0, 0, 1, 0, 0);
      g2.clearRect(0, 0, overlay.width, overlay.height);
      overlayEmpty = !want;
      if (!want) return;
      g2.setTransform(dpr, 0, 0, dpr, 0, 0);
      g2.font = `500 ${LABEL_FONT_PX}px ui-monospace, 'SF Mono', Menlo, Consolas, monospace`;
      g2.textAlign = "center";
      g2.textBaseline = "middle";
      g2.lineJoin = "round";
      const cache = new Map();
      const proj = (id) => {
        let v = cache.get(id);
        if (v !== undefined) return v;
        const p = ctx.layout.getNodePosition(id);
        v = p ? ctx.toScreen(p.x, p.y, 0) : null;
        cache.set(id, v);
        return v;
      };
      const placed = [];
      const overlaps = (x0, y0, x1, y1) => placed.some((r) => !(x1 < r[0] || x0 > r[2] || y1 < r[1] || y0 > r[3]));
      const draw = (link, color, force) => {
        const a = proj(link.fromId), b = proj(link.toId);
        if (!a || !b) return false;
        const text = textOf(link);
        if (!text) return false;
        const len = Math.hypot(b.x - a.x, b.y - a.y);
        const tw = g2.measureText(text).width;
        if (!force && len < tw + 24) return false;
        const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
        let ang = Math.atan2(b.y - a.y, b.x - a.x);
        if (ang > Math.PI / 2 || ang < -Math.PI / 2) ang += Math.PI; // keep text upright
        const hw = Math.abs(Math.cos(ang)) * tw / 2 + 6, hh = Math.abs(Math.sin(ang)) * tw / 2 + 7;
        if (!force && overlaps(mx - hw, my - hh, mx + hw, my + hh)) return false;
        placed.push([mx - hw, my - hh, mx + hw, my + hh]);
        g2.save();
        g2.translate(mx, my);
        g2.rotate(ang);
        g2.lineWidth = 3;
        g2.strokeStyle = "rgba(10,12,16,0.85)";
        g2.strokeText(text, 0, -6);
        g2.fillStyle = color;
        g2.fillText(text, 0, -6);
        g2.restore();
        return true;
      };
      for (const l of groups.hover.links) draw(l, "#dfe6f3", true);
      // Selected edges are labelled only with "Relationship labels" on (as in Sigma),
      // first in line and without overlapping each other.
      if (showAll) for (const l of groups.selected.links) draw(l, "#b8c8ea", false);
      for (const l of groups.path.links) draw(l, "#b8c8ea", true);
      if (showAll) {
        if (performance.now() - chosenAt > LABEL_PICK_MS || !chosen.length) chooseAll(proj);
        let n = 0;
        for (const l of chosen) {
          if (n >= LABEL_CAP) break;
          if (draw(l, "#8a93a3", false)) n++;
        }
      }
    }

    let labelsDirty = true;
    ctx.onFrame((change) => {
      if (change.structure) { structureDirty = true; labelText = new Map(); chosen = []; }
      if (change.positions || change.camera || change.structure || labelsDirty) {
        labelsDirty = false;
        drawLabels();
      }
    });

    function redraw() {
      labelsDirty = true;
      ctx.scene.renderFrame();
    }

    const linksFor = (pairs) => {
      const out = [];
      for (const [from, to] of pairs) {
        const l = ctx.graph.getLink(from, to);
        if (l) out.push(l);
      }
      return out;
    };

    return {
      pickEdge,
      _pickCPU: pickCPU, // exposed for tests/benchmarks
      _pickGPU: pickGPU,
      /** [[fromId, toId], ...] of the selected (amber) edges */
      setSelected(pairs) { groups.selected.links = linksFor(pairs); groupsDirty = true; redraw(); },
      /** [[fromId, toId], ...] of a highlighted path */
      setPath(pairs) { groups.path.links = linksFor(pairs); groupsDirty = true; redraw(); },
      /** Links in focus (drawn lit), or null when nothing is: everything at full ink */
      setFocus(links) {
        focusOn = !!links;
        groups.focus.links = links || [];
        groupsDirty = true;
        redraw();
      },
      setShowAllLabels(on) { showAll = !!on; chosen = []; redraw(); },
      setArrows(on) { arrowsOn = !!on; redraw(); },
      /** Labels read link data: call after it changes */
      refreshLabels() { labelText = new Map(); redraw(); },
      hovered: () => hovered,
      /** Forget the hovered edge (the graph was cleared under it) */
      clearHover() { setHover(null); },
      dispose() {
        if (hoverRAF) cancelAnimationFrame(hoverRAF);
        overlay.remove();
      },
    };
  },
};
