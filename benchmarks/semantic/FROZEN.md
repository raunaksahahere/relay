# What was fixed before the fresh pairs were scored

| | sha256 |
|---|---|
| `pairs-fresh.txt` (411 pairs: 161 same, 250 different) | `955963e1370220c5f571f7b7f1404703e7adcdcc63a93d2326f4ba14e96470c1` |
| `apps/gateway/src/semantic.rs` at 49e6d89 | `1efd272f5c1e0941e47e03095bed7ec36ea1b34b9d90bd4a62934e523cffdc3a` |
| the same file above its tests (`head -662`), which is the matcher | `9bf480570d9164e0d40a1abaf9b3d4434d3bb613fda699586d5fa1db1e2af72f` |
| model `nomic-embed-text`, digest in Ollama | `0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f` |

Settings: the defaults. Threshold 0.95, margin 0.02, all subject words must agree, no protected terms.
Main result: the default rule at 0.95, over all fresh pairs with the labels as their author gave them.
