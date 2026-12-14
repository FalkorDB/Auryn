# auryn-cpp

C++ language plugin for Auryn: a fast tree-sitter-cpp engine extracting namespaces/classes/structs/unions/enums (incl. `enum class`)/methods/fields/params/free functions, the class hierarchy (EXTENDS, multiple inheritance), templates, #includes/macros, and calls -- including out-of-line `Class::method` definitions resolved back to their class. An opt-in deep pass runs scip-clang (set `AURYN_SCIP_CLANG`; it needs a `compile_commands.json`) to resolve calls through Clang.

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[cpp]"               # Auryn with only this plugin
```

## License

MIT. See the [LICENSE](https://github.com/FalkorDB/Auryn/blob/main/packages/cpp/LICENSE).
