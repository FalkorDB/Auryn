# auryn-go

Go language plugin for Auryn: a fast tree-sitter-go engine extracting packages/structs/interfaces/functions/methods/fields/params/consts, Go embedding (EMBEDS), and calls. A deep pass runs scip-go (go/types) when it is on `PATH` or `AURYN_SCIP_GO` names it: it resolves calls precisely and adds method-level IMPLEMENTS (structural interface satisfaction).

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[go]"                # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/go/LICENSE).
