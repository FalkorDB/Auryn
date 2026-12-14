# auryn-typescript

TypeScript/JavaScript language plugin for Auryn: one fast tree-sitter engine over the whole JS/TS family (.ts/.tsx/.js/.jsx/.mjs/.cjs), extracting classes/interfaces/enums/type-aliases/functions/methods/params, the ES-module import graph, and calls -- including JSX component usage (`<Card />` calls `Card`) and module-scope calls (attributed to the Module). A deep pass runs scip-typescript (the TypeScript compiler) when it is on `PATH` or `AURYN_SCIP_TYPESCRIPT` names it, to resolve calls precisely.

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[typescript]"        # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/typescript/LICENSE).
