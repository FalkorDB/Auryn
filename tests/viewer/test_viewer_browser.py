"""Browser smoke test of the viewer UI: the real Flask app over a seeded graph, driven
with real mouse/keyboard input in Chromium, Firefox and WebKit (Safari's engine).

Covers what a user does first: load and settle, click (highlight + inspector), shift-click
(multi-select), ctrl-drag lasso, Delete, double-click expand (existing nodes stay put),
hover focus -- with no JS errors along the way.

Needs Playwright and its browsers (`pip install playwright && playwright install`);
skipped otherwise, and per browser when that browser isn't installed.
"""

from __future__ import annotations

import threading

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from werkzeug.serving import make_server  # noqa: E402

from auryn.core.graph_client import GraphWriter  # noqa: E402
from auryn.ingestors.sql.config import SQLSourceConfig  # noqa: E402
from auryn.ingestors.sql.ingestor import SQLIngestor  # noqa: E402
from auryn.viewer.app import create_app  # noqa: E402

import sqlalchemy as sa  # noqa: E402


def _build_sample_db(db_path) -> str:
    """Two tables and a foreign key: ~11 nodes once ingested (as in test_api.py)."""
    dsn = f"sqlite:///{db_path}"
    engine = sa.create_engine(dsn)
    metadata = sa.MetaData()
    sa.Table("authors", metadata,
             sa.Column("id", sa.Integer, primary_key=True),
             sa.Column("name", sa.String(100), nullable=False))
    sa.Table("books", metadata,
             sa.Column("id", sa.Integer, primary_key=True),
             sa.Column("title", sa.String(200), nullable=False),
             sa.Column("author_id", sa.Integer, sa.ForeignKey("authors.id"), nullable=False))
    metadata.create_all(engine)
    engine.dispose()
    return dsn


# Screen position (page CSS px) of a node, and the ids of the drawn nodes.
_JS_HELPERS = """
window.__t = {
  ids: () => { const ids = []; __gv.g.forEachNode((n) => { ids.push(n.id); }); return ids; },
  at: (id) => {
    const v = __gv.viva, p = v.layout.getNodePosition(id), s = v.view.toScreen(p.x, p.y);
    const r = v.canvas.getBoundingClientRect();
    return { x: r.left + s.x, y: r.top + s.y };
  },
  pos: () => {
    const out = {}; const L = __gv.viva.layout;
    __gv.g.forEachNode((n) => { const p = L.getNodePosition(n.id); out[n.id] = [p.x, p.y]; });
    return out;
  },
  canvas: () => { const r = __gv.viva.canvas.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; },
  // a linked pair of nodes, each the one a click on its centre hits
  pair: () => {
    const v = __gv.viva;
    const hits = (id) => {
      const p = v.layout.getNodePosition(id), s = v.view.toScreen(p.x, p.y);
      const h = v.view.pick(s.x, s.y);
      return !!h && !!h.node && h.node.id === id;
    };
    let pick = null;
    __gv.g.forEachLink((l) => {
      if (!pick && l.fromId !== l.toId && hits(l.fromId) && hits(l.toId)) pick = [l.fromId, l.toId];
    });
    return pick;
  },
};
"""


def _wait_camera_still(page, timeout_ms=5_000):
    """Until a fit is over: the view stops following the drawing (it re-frames for ~0.7 s
    after a fit, e.g. when the inspector opens) and a node's screen position holds."""
    page.wait_for_function("!__gv._fitter.following()", timeout=timeout_ms)
    probe = "() => { const id = __t.ids()[0]; const p = __t.at(id); return [Math.round(p.x), Math.round(p.y)]; }"
    last, waited = None, 0
    while waited < timeout_ms:
        now = page.evaluate(probe)
        if now == last:
            return
        last = now
        page.wait_for_timeout(200)
        waited += 200
    raise AssertionError("the camera kept moving")


@pytest.fixture
def viewer_url(tmp_path, graph, falkordb_connection):
    dsn = _build_sample_db(tmp_path / "sample.db")
    SQLIngestor(SQLSourceConfig(dsn=dsn, database_name="sample")).run(GraphWriter(graph))
    server = make_server("127.0.0.1", 0, create_app(falkordb_connection), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", graph.name
    finally:
        server.shutdown()


@pytest.fixture(scope="module")
def playwright():
    with sync_api.sync_playwright() as pw:
        yield pw


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_side_panel_interactions(browser_name, playwright, viewer_url):
    url, graph_name = viewer_url
    try:
        browser = getattr(playwright, browser_name).launch()
    except Exception as exc:
        pytest.skip(f"{browser_name} unavailable: {exc}")
    try:
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(f"localStorage.setItem('auryn.lastGraph', {graph_name!r});")
        page.goto(url)
        page.wait_for_function("window.__gv && __gv.order() > 0", timeout=20_000)
        toggle = page.locator("#panel-toggle")
        panel = page.locator("#side-panel")
        handle = page.locator("#side-resizer")
        assert toggle.get_attribute("aria-expanded") == "true"
        assert panel.is_visible()
        assert page.locator("#status").is_visible()
        assert page.locator("#stat-nodes").inner_text().strip()
        assert page.locator("#stat-edges").inner_text().strip()
        assert page.locator("#graph").bounding_box()["x"] > 0

        toggle.click()
        assert toggle.get_attribute("aria-expanded") == "false"
        assert not panel.is_visible()
        assert page.locator("#graph").bounding_box()["x"] == 0
        toggle.click()
        assert panel.is_visible()

        box = handle.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 200, y, steps=5)
        page.mouse.up()
        assert handle.get_attribute("aria-valuenow") == "528"
        handle.focus()
        page.keyboard.press("ArrowRight")
        assert handle.get_attribute("aria-valuenow") == "544"
        assert page.evaluate("localStorage.getItem('auryn.sidePanelWidth')") == "544"

        page.reload()
        page.wait_for_function("window.__gv && __gv.order() > 0", timeout=20_000)
        assert handle.get_attribute("aria-valuenow") == "544"
        page.set_viewport_size({"width": 500, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '420'")
        assert page.evaluate("localStorage.getItem('auryn.sidePanelWidth')") == "544"
        handle.focus()
        page.keyboard.press("ArrowRight")  # blocked by the viewport clamp: must not overwrite the saved width
        assert handle.get_attribute("aria-valuenow") == "420"
        assert page.evaluate("localStorage.getItem('auryn.sidePanelWidth')") == "544"
        box = handle.bounding_box()  # press, widen the window mid-press, release without moving
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '420'")
        page.mouse.up()
        assert handle.get_attribute("aria-valuenow") == "544"  # restored on release, not on some later resize
        page.set_viewport_size({"width": 500, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '420'")
        handle.click()  # a click without a drag must not save the viewport-clamped width either
        assert page.evaluate("localStorage.getItem('auryn.sidePanelWidth')") == "544"
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '544'", timeout=5_000)

        box = handle.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 40, y)
        assert handle.get_attribute("aria-valuenow") == "584"
        page.set_viewport_size({"width": 650, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '570'")
        page.mouse.move(x + 40, y + 5)  # a later move while clamped keeps the requested 584, not 570
        page.mouse.up()
        assert page.evaluate("localStorage.getItem('auryn.sidePanelWidth')") == "584"
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '584'")

        mobile = browser.new_page(viewport={"width": 600, "height": 900})
        mobile.on("pageerror", lambda e: errors.append(str(e)))
        mobile.add_init_script(f"localStorage.setItem('auryn.lastGraph', {graph_name!r});")
        mobile.goto(url)
        mobile.wait_for_function("window.__gv && __gv.order() > 0", timeout=20_000)
        mobile.wait_for_function("document.querySelector('#panel-toggle').getAttribute('aria-expanded') === 'false'")
        assert mobile.locator("#panel-toggle").get_attribute("aria-expanded") == "false"
        assert not mobile.locator("#side-panel").is_visible()
        mobile.locator("#panel-toggle").click()
        assert mobile.locator("#side-panel").is_visible()
        assert mobile.locator("#graph").bounding_box()["x"] > 0
        mobile.close()
        assert not errors, errors
    finally:
        browser.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_side_panel_narrow_viewport_preserves_graph_space(browser_name, playwright, viewer_url):
    url, _ = viewer_url
    try:
        browser = getattr(playwright, browser_name).launch()
    except Exception as exc:
        pytest.skip(f"{browser_name} unavailable: {exc}")
    try:
        page = browser.new_page(viewport={"width": 320, "height": 900})
        page.goto(url)
        page.wait_for_function("document.querySelector('#panel-toggle').getAttribute('aria-expanded') === 'false'")
        page.locator("#panel-toggle").click()
        handle = page.locator("#side-resizer")
        assert handle.get_attribute("aria-valuenow") == "240"
        assert handle.get_attribute("aria-valuemin") == "240"
        assert page.locator("#graph").bounding_box()["width"] == 48
        page.evaluate("""() => {
          document.documentElement.style.setProperty('--gap', '20px');
          window.dispatchEvent(new Event('resize'));
        }""")
        assert handle.get_attribute("aria-valuenow") == "232"
        assert page.locator("#graph").bounding_box()["width"] == 48
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_function("document.querySelector('#side-resizer').getAttribute('aria-valuenow') === '328'")
    finally:
        browser.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_side_panel_when_storage_is_blocked(browser_name, playwright, viewer_url):
    url, graph_name = viewer_url
    try:
        browser = getattr(playwright, browser_name).launch()
    except Exception as exc:
        pytest.skip(f"{browser_name} unavailable: {exc}")
    try:
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        warnings: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda msg: warnings.append(msg.text) if msg.type == "warning" else None)
        page.add_init_script("""Object.defineProperty(window, 'localStorage', {
          get() { throw new DOMException('Access denied', 'SecurityError'); }
        });""")
        page.goto(url)
        # Blocked storage can't restore the last graph, and a shared server may hold several: pick it.
        page.wait_for_function(f"[...document.querySelectorAll('#graph-picker option')].some(o => o.value === {graph_name!r})")
        if page.locator("#graph-picker").input_value() != graph_name:
            page.locator("#graph-picker").select_option(graph_name)
        page.wait_for_function("window.__gv && __gv.order() > 0", timeout=20_000)
        page.locator("#panel-toggle").click()
        assert page.locator("#panel-toggle").get_attribute("aria-expanded") == "false"
        page.locator("#panel-toggle").click()
        page.locator("#side-resizer").focus()
        page.keyboard.press("ArrowRight")
        assert page.locator("#side-resizer").get_attribute("aria-valuenow") == "344"
        assert warnings
        assert not errors, errors
    finally:
        browser.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_side_panel_updates_canvas_and_picking(browser_name, playwright, viewer_url):
    url, graph_name = viewer_url
    try:
        browser = getattr(playwright, browser_name).launch()
    except Exception as exc:
        pytest.skip(f"{browser_name} unavailable: {exc}")
    try:
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.add_init_script(f"localStorage.setItem('auryn.lastGraph', {graph_name!r});")
        page.goto(url)
        page.wait_for_function("window.__gv && __gv.order() > 0 && !__gv.viva.isRunning()", timeout=20_000)
        page.evaluate(_JS_HELPERS)

        def verify_canvas():
            page.wait_for_function("""() => {
              const c = __gv.viva.canvas;
              return c.width === Math.round(c.offsetWidth * devicePixelRatio) &&
                     c.height === Math.round(c.offsetHeight * devicePixelRatio);
            }""", timeout=5_000)
            _wait_camera_still(page)
            pair = page.evaluate("__t.pair()")
            assert pair
            point = page.evaluate("(id) => __t.at(id)", pair[0])
            page.evaluate("__gv.select(null)")
            page.mouse.click(point["x"], point["y"])
            page.wait_for_function("(id) => __gv.selectedId === id", arg=pair[0], timeout=3_000)

        page.locator("#panel-toggle").click()
        verify_canvas()
        page.locator("#panel-toggle").click()
        verify_canvas()
        handle = page.locator("#side-resizer")
        handle.focus()
        page.keyboard.press("ArrowRight")
        verify_canvas()
        box = handle.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 150, y, steps=5)
        page.mouse.up()
        verify_canvas()
    finally:
        browser.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_viewer_core_interactions(browser_name, playwright, viewer_url):
    url, graph_name = viewer_url
    try:
        browser = getattr(playwright, browser_name).launch()
    except Exception as exc:  # browser not installed (`playwright install <name>`)
        pytest.skip(f"{browser_name} unavailable: {exc}")
    try:
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(f"localStorage.setItem('auryn.lastGraph', {graph_name!r});")
        page.goto(url)

        # loads, draws and stops moving
        page.wait_for_function("window.__gv && __gv.order() > 0", timeout=20_000)
        page.wait_for_function("!__gv.viva.isRunning()", timeout=20_000)
        page.evaluate(_JS_HELPERS)
        # Captions off: a click on a caption picks its node, which would make the
        # clicks below depend on where labels happen to land.
        page.evaluate("""() => { const c = document.getElementById('pref-captions');
                                  c.checked = false; c.dispatchEvent(new Event('change')); }""")
        order = page.evaluate("__gv.order()")
        assert order == len(page.evaluate("__t.ids()")) >= 5
        _wait_camera_still(page)  # past the final fit
        settled = page.evaluate("__t.pos()")
        page.wait_for_timeout(500)  # an observation window, on purpose: nothing may drift during it
        assert page.evaluate("__t.pos()") == settled, "the drawing kept moving after it settled"

        # hiding a category and showing it again puts its nodes back where they were
        cat = page.locator('.cat[data-label="Column"]')
        cat.click()
        page.wait_for_function("() => { let n = 0; __gv.g.forEachNode((x) => { n++; }); return n < __gv.order(); }")
        cat.click()
        page.wait_for_function("() => { let n = 0; __gv.g.forEachNode((x) => { n++; }); return n === __gv.order(); }")
        assert page.evaluate("__t.pos()") == settled, "re-shown nodes didn't return to their places"
        _wait_camera_still(page)  # a category toggle re-fits the view (animated)

        pair = page.evaluate("__t.pair()")
        assert pair, "no linked node pair whose centres are both clickable"
        a, b = pair

        # hover focuses a node (it and its neighbours stay lit)
        pa = page.evaluate("(id) => __t.at(id)", a)
        page.mouse.move(pa["x"], pa["y"])
        page.wait_for_function("(id) => __gv.hoveredId === id", arg=a, timeout=3_000)
        assert page.evaluate("(id) => !!(__gv._focus && __gv._focus.nodes && __gv._focus.nodes.has(id))", b)

        # click: single highlight + inspector, no multi-selection
        page.mouse.click(pa["x"], pa["y"])
        page.wait_for_function("(id) => __gv.selectedId === id", arg=a, timeout=3_000)
        assert page.evaluate("__gv.selectionCount()") == 0

        # right-click opens the inspector on that node
        page.mouse.click(pa["x"], pa["y"], button="right")
        page.wait_for_selector("#inspector.open", timeout=3_000)

        # shift-click toggles nodes in the multi-selection; the selection bar shows it
        pb = page.evaluate("(id) => __t.at(id)", b)
        page.keyboard.down("Shift")
        page.mouse.click(pb["x"], pb["y"])
        page.keyboard.up("Shift")
        page.wait_for_function("__gv.selectionCount() >= 1", timeout=3_000)
        assert b in page.evaluate("__gv.getSelection().nodes")

        # dragging a selected node moves only that node, even with others selected
        page.keyboard.down("Shift")
        page.mouse.click(pa["x"], pa["y"])
        page.keyboard.up("Shift")
        page.wait_for_function("(ids) => ids.every((i) => __gv.getSelection().nodes.includes(i))", arg=[a, b])
        before = page.evaluate("__t.pos()")
        page.mouse.move(pb["x"], pb["y"])
        page.mouse.down()
        page.mouse.move(pb["x"] + 40, pb["y"] + 30, steps=6)
        page.mouse.move(pb["x"] + 80, pb["y"] + 60, steps=6)
        page.mouse.up()
        after = page.evaluate("__t.pos()")
        moved = sorted(i for i in before if after.get(i) != before[i])
        assert moved == [b], f"drag moved {moved}, expected only {b}"
        pb = page.evaluate("(id) => __t.at(id)", b)
        page.keyboard.down("Shift")
        page.mouse.click(pa["x"], pa["y"])  # back to just b selected
        page.keyboard.up("Shift")

        # click on empty space clears it
        left, top, width, height = page.evaluate("__t.canvas()")
        page.mouse.click(left + 5, top + height - 5)
        page.wait_for_function("__gv.selectionCount() === 0 && !__gv.selectedId", timeout=3_000)

        # Delete removes the selected node; double-click on its neighbour brings it back,
        # and the nodes already drawn don't move
        page.keyboard.down("Shift")
        page.mouse.click(pb["x"], pb["y"])
        page.keyboard.up("Shift")
        page.wait_for_function("__gv.selectionCount() === 1", timeout=3_000)
        page.keyboard.press("Delete")
        page.wait_for_function("(n) => __gv.order() === n - 1", arg=order, timeout=3_000)
        before = page.evaluate("__t.pos()")
        pa = page.evaluate("(id) => __t.at(id)", a)
        page.mouse.dblclick(pa["x"], pa["y"])
        page.wait_for_function("(id) => !!__gv.g.getNode(id)", arg=b, timeout=10_000)
        page.wait_for_function("!__gv.viva.isRunning()", timeout=10_000)
        after = page.evaluate("__t.pos()")
        moved = [i for i, p in before.items() if i in after and after[i] != p]
        assert not moved, f"expanding moved existing nodes: {moved}"

        # ctrl-drag lasso over the whole canvas selects every node
        page.mouse.move(left + 2, top + 2)
        page.keyboard.down("Control")
        page.mouse.down()
        page.mouse.move(left + width / 2, top + height / 2, steps=5)
        page.mouse.move(left + width - 2, top + height - 2, steps=5)
        page.mouse.up()
        page.keyboard.up("Control")
        page.wait_for_function("__gv.selectionCount() >= __gv.order()", timeout=3_000)

        # ...and Delete clears the canvas
        page.keyboard.press("Delete")
        page.wait_for_function("__gv.order() === 0", timeout=3_000)

        assert not errors, errors
    finally:
        browser.close()
