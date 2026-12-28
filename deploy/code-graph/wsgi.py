"""The site's WSGI entry point: Auryn's graph viewer in public mode over the baked-in graphs."""

import os
from pathlib import Path

from falkordb import FalkorDB
from flask import send_from_directory

from auryn.viewer.app import create_app

client = FalkorDB(host="127.0.0.1", port=6379, username="viewer", password=os.environ["VIEWER_PASSWORD"])
app = create_app(client, "0.0.0.0", public=True, default_graph="libvalkey")  # opens on one connected graph

# The site wears FalkorDB's icon (from falkordb.com). Browsers ask for these paths at the root even
# when the page names no icon; the viewer itself ships none, so a local `auryn view` is unchanged.
ICONS = Path(__file__).parent / "icons"


def _icon(name):
    return lambda: send_from_directory(ICONS, name, max_age=86400)


for _name in ("favicon.ico", "favicon.svg", "favicon-96x96.png", "apple-touch-icon.png"):
    app.add_url_rule(f"/{_name}", f"site_icon_{_name}", _icon(_name))
