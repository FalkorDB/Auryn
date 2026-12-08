# auryn-markdown

Documentation plugin for Auryn and the producer of the documentation layer (ADR 0009). It reads Markdown and reStructuredText docs with standard parsers (pulldown-cmark via pyromark, docutils) into Document and Section nodes, and a `docs` enrichment links what the docs and doc comments name to the code (MENTIONS), keeping a `CodeRef` placeholder for a name it cannot link. Translated and old-version copies of the docs are left out. Depends on auryn-core, pyromark and docutils.

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[markdown]"          # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/markdown/LICENSE).
