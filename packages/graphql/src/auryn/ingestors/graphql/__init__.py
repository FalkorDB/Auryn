"""The GraphQL seam -- a registered graph enrichment (post-pass), not a BaseIngestor or a CLI command.
It runs after the language ingestors (via core.ingest.run_post_hooks, on both the full and incremental
paths), mints the repo's GraphQL schema as a contract, and links a client's `gql` operation and a
server's resolver to the shared schema coordinate across languages. See stitch.py."""

from auryn.core.registry import GraphEnrichment, register_graph_enrichment
from auryn.ingestors.graphql.stitch import run as _run

# order=300: after the HTTP stitch (200). The two seams share INVOKES; if one caller/resolver pair is
# linked through BOTH protocols, merge_edges keeps a single edge whose provenance is the last writer's --
# running last makes that GraphQL's, and the HTTP stitch never deletes a GraphQL-owned edge.
register_graph_enrichment(GraphEnrichment(name="graphql-schema", run=_run, order=300, pure=True))

__all__ = ["_run"]
