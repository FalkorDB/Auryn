"""The site's WSGI entry point: Auryn's graph viewer in public mode over the baked-in graphs."""

import os

from falkordb import FalkorDB

from auryn.viewer.app import create_app

client = FalkorDB(host="127.0.0.1", port=6379, username="viewer", password=os.environ["VIEWER_PASSWORD"])
app = create_app(client, "0.0.0.0", public=True, default_graph="mini-redis")  # opens on one connected graph
