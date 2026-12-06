"""The GraphQL seam -- a registered graph enrichment (post-pass), not a BaseIngestor or a CLI command.
It runs after the language ingestors (via core.ingest.run_post_hooks, on both the full and incremental
paths), mints the repo's GraphQL schema as a contract, and links a client's `gql` operation and a
server's resolver to the shared schema coordinate across languages. See stitch.py."""

from auryn.core.registry import GraphEnrichment, register_graph_enrichment
from auryn.ingestors.graphql.stitch import run as _run

register_graph_enrichment(GraphEnrichment(name="graphql-schema", run=_run, pure=True))

__all__ = ["_run"]
