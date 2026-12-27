#!/bin/bash
# Run time: FalkorDB on loopback with the graphs baked into the image, then the viewer in public
# mode on $PORT. The viewer signs in as a user that may only read graphs, with a password made
# fresh on each start, so nothing it is sent can write, reconfigure the server or lift its caps.
# Both run as children of this script: when either exits, so does the container (and the platform
# restarts it); a stop signal reaches both.
set -euo pipefail
# No one query can take much memory: FalkorDB stops a query past 256 MB (QUERY_MEM_CAPACITY), and
# a reply past 16 MB closes the connection before the viewer reads it, so no answer (a huge list in
# one row passes the viewer's 2,000-result cap) can fill the web worker's memory.
redis-server --port 6379 --bind 127.0.0.1 --save "" --appendonly no \
  --client-output-buffer-limit "normal 16mb 16mb 0" \
  --dir /data --dbfilename graphs.rdb \
  --loadmodule "$FALKORDB_BIN_PATH/falkordb.so" \
    TIMEOUT_DEFAULT 15000 TIMEOUT_MAX 15000 RESULTSET_SIZE 10000 MAX_QUEUED_QUERIES 50 \
    QUERY_MEM_CAPACITY 268435456 &
db=$!
stop() { kill -TERM "$db" ${web:+"$web"} 2>/dev/null || true; }
trap 'stop; wait; exit 143' TERM INT
until redis-cli ping >/dev/null 2>&1; do kill -0 "$db" || exit 1; sleep 0.2; done
VIEWER_PASSWORD=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
export VIEWER_PASSWORD
redis-cli -e ACL SETUSER viewer on ">$VIEWER_PASSWORD" '~*' resetchannels -@all \
  +ping +hello +client +info '+graph.ro_query' '+graph.list' '+graph.explain' >/dev/null
redis-cli -e ACL SETUSER default off >/dev/null
echo "graphs: $(redis-cli --user viewer --pass "$VIEWER_PASSWORD" --no-auth-warning GRAPH.LIST | tr '\n' ' ')"
gunicorn --chdir /app --workers 2 --threads 8 --timeout 60 --bind "0.0.0.0:${PORT:-8080}" wsgi:app &
web=$!
# Poll rather than `wait -n`, which in some bash releases misses a child that exited before it was called.
# The sleep runs in the background so a stop signal is handled at once.
while kill -0 "$db" 2>/dev/null && kill -0 "$web" 2>/dev/null; do sleep 1 & wait $! || true; done
echo "$(kill -0 "$db" 2>/dev/null && echo the viewer || echo FalkorDB) exited: stopping the container" >&2
stop; wait || true
exit 1
