from html.parser import HTMLParser

from auryn.viewer.app import create_app


class _PageElements(HTMLParser):
    """Track elements and the ids of their ancestors."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.elements = {}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        element_id = attributes.get("id")
        if element_id:
            self.elements[element_id] = {
                "tag": tag,
                "attrs": attributes,
                "ancestors": [parent_id for _, parent_id in self.stack if parent_id],
            }
        if tag not in self.VOID:
            self.stack.append((tag, element_id))

    def handle_endtag(self, tag):
        while self.stack:
            if self.stack.pop()[0] == tag:
                break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)


def _client(falkordb_connection):
    return create_app(falkordb_connection).test_client()


def _page(client):
    parser = _PageElements()
    parser.feed(client.get("/").get_data(as_text=True))
    return parser.elements


def test_left_panel_toggle_and_resizer_are_accessible(falkordb_connection):
    elements = _page(_client(falkordb_connection))
    toggle = elements["panel-toggle"]
    resizer = elements["side-resizer"]

    assert toggle["tag"] == "button"
    assert toggle["ancestors"][-1] == "command-panel"
    assert toggle["attrs"]["aria-controls"] == "command-panel side-panel"
    assert toggle["attrs"]["aria-expanded"] in ("true", "false")
    assert resizer["attrs"]["role"] == "separator"
    assert resizer["attrs"]["aria-orientation"] == "vertical"
    assert resizer["attrs"]["aria-label"] == "Resize panel"
    assert resizer["attrs"]["tabindex"] == "0"
    assert {"aria-valuemin", "aria-valuemax", "aria-valuenow"} <= resizer["attrs"].keys()


def test_graph_status_counts_are_inside_the_left_panel(falkordb_connection):
    elements = _page(_client(falkordb_connection))

    assert elements["side-panel"]["tag"] == "section"
    assert "side-panel" in elements["status"]["ancestors"]
    for element_id in ("stat-nodes", "stat-edges", "stat-note"):
        assert "side-panel" in elements[element_id]["ancestors"]


def test_status_footer_stays_hidden_until_a_graph_is_loaded(falkordb_connection):
    css = _client(falkordb_connection).get("/css/app.css").get_data(as_text=True)

    assert ".status[hidden] { display: none; }" in css


def test_left_panel_css_reserves_canvas_space_without_stretching_on_mobile(falkordb_connection):
    css = _client(falkordb_connection).get("/css/app.css").get_data(as_text=True)

    assert "--side-w: 328px;" in css
    assert "width: var(--side-w);" in css
    assert "left: calc(var(--side-effective-w) + 2 * var(--gap));" in css
    assert "body.side-collapsed #graph { left: 0; }" in css
    assert "body.side-collapsed .side-resizer { display: none; }" in css
    assert ".command, .legend, .inspector { width: calc(100vw" not in css
    assert "#graph { left: 0; }" not in css.replace("body.side-collapsed #graph { left: 0; }", "")
    assert "@media (max-width: 820px)" in css


def test_panel_resize_is_wired_for_pointer_keyboard_and_persistence(falkordb_connection):
    source = _client(falkordb_connection).get("/js/app.js").get_data(as_text=True)

    assert "const SIDE_DEFAULT_W = 328;" in source
    assert "const SIDE_MIN_W = 300;" in source
    assert "const SIDE_MAX_W = 720;" in source
    assert 'const SIDE_WIDTH_KEY = "auryn.sidePanelWidth";' in source
    assert 'handle.addEventListener("pointerdown"' in source
    assert 'window.addEventListener("pointermove"' in source
    assert 'window.addEventListener("pointerup"' in source
    assert 'handle.addEventListener("keydown"' in source
    assert "setSidePanelWidth(" in source
    assert "setSidePanelOpen(window.innerWidth > 820)" in source


def test_panel_resize_clamps_to_minimum_maximum_and_canvas_reserve(falkordb_connection):
    source = _client(falkordb_connection).get("/js/app.js").get_data(as_text=True)

    assert "const SIDE_KEY_STEP = 16;" in source
    assert "window.innerWidth - 2 * 16 - 48" in source
    assert "Math.max(SIDE_MIN_W" in source
