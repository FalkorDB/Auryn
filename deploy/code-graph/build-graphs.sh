#!/bin/bash
# Build time: ingest every repository in repos.txt into a local FalkorDB and save the database
# to $1 (an RDB file the running site loads). Fails the build if any repository fails.
set -euo pipefail
out=$1
here=$(cd "$(dirname "$0")" && pwd)
export AURYN_EMBED=0 AURYN_HOME=/tmp/auryn-home
redis-server --port 6379 --bind 127.0.0.1 --save "" --appendonly no --daemonize yes \
  --dir /tmp --dbfilename graphs.rdb --loadmodule "$FALKORDB_BIN_PATH/falkordb.so"
until redis-cli ping >/dev/null 2>&1; do sleep 0.2; done
grep -v '^\s*\(#\|$\)' "$here/repos.txt" | while read -r name repo sha; do
  echo "== $name: $repo@$sha"
  auryn ingest --host 127.0.0.1 --port 6379 --graph-name "$name" \
    repo "https://github.com/$repo" --ref "$sha" --project-name "$name" --deep off --trigger manual
  # the project's source is the repository, not the clone this build made
  redis-cli GRAPH.QUERY "$name" "CYPHER url='https://github.com/$repo' MATCH (p:Project) SET p.repo_uri = \$url" >/dev/null
  redis-cli GRAPH.RO_QUERY "$name" "MATCH (n) RETURN count(n)" | sed -n 2p | sed "s/^/   nodes: /"
done
redis-cli SAVE >/dev/null
redis-cli SHUTDOWN NOSAVE >/dev/null 2>&1 || true
cp /tmp/graphs.rdb "$out"
