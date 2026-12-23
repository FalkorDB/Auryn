# code-graph.falkordb.com: Auryn's graph viewer, read-only, over graphs of public repositories
# built into the image. Build from the repository root:
#   docker build -f deploy/code-graph/Dockerfile -t code-graph .
FROM falkordb/falkordb:v4.24.1 AS app
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy PATH=/opt/venv/bin:$PATH
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# Auryn from this checkout, every plugin, at the versions uv.lock pins: the site runs the code it
# was built from
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock README.md LICENSE /src/
COPY packages /src/packages
RUN cd /src && uv sync --frozen --no-dev --no-editable --python 3.12 \
    && uv pip install --python /opt/venv/bin/python gunicorn==23.0.0 && rm -rf /root/.cache

FROM app AS graphs
COPY deploy/code-graph/repos.txt deploy/code-graph/build-graphs.sh /build/
RUN /build/build-graphs.sh /build/graphs.rdb

FROM app
COPY --from=graphs /build/graphs.rdb /data/graphs.rdb
COPY deploy/code-graph/start.sh deploy/code-graph/wsgi.py /app/
COPY deploy/code-graph/icons /app/icons
EXPOSE 8080
ENTRYPOINT ["/app/start.sh"]
