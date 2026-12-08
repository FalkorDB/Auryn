"""The `docs` stitch registration -- the `auryn.enrichments` entry-point target (ADR 0009).

Kept separate from plugin.py (the GitLanguage) so the two roles register independently, and
import-light: `stitch` (with doc_links and matching) pulls in only core graph helpers and the link
helpers, no parser, so enrichment discovery never imports the Markdown engine."""

from __future__ import annotations

from auryn.core.registry import GraphEnrichment, register_graph_enrichment
from auryn.ingestors.markdown.stitch import ALL_LINKS_ENV
from auryn.ingestors.markdown.stitch import run as _run

register_graph_enrichment(GraphEnrichment(name="docs", run=_run, pure=True, env=(ALL_LINKS_ENV,)))

__all__ = ["_run"]
