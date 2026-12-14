# Third-party notices

Auryn is MIT-licensed (see [LICENSE](LICENSE)). It also ships the third-party code below, which keeps
its own license. Full license texts travel with the code, inside the published `auryn-core` package.

## VivaGraphJS

The graph viewer renders with [VivaGraphJS](https://github.com/anvaka/VivaGraphJS) by Andrei
Kashcha, vendored as a prebuilt bundle.

| | |
|---|---|
| Version | 1.0.0-alpha.3 |
| License | BSD-3-Clause |
| Bundle | [`packages/core/src/auryn/viewer/static/js/vendor/vivagraph.min.js`](packages/core/src/auryn/viewer/static/js/vendor/vivagraph.min.js) |
| License and upstream notices | [`vivagraph.LICENSE.txt`](packages/core/src/auryn/viewer/static/js/vendor/vivagraph.LICENSE.txt) (VivaGraph's `LICENSE` + `THIRD-PARTY-NOTICES.md`, verbatim) |
| Bundled libraries' licenses | [`vivagraph.bundled-licenses.txt`](packages/core/src/auryn/viewer/static/js/vendor/vivagraph.bundled-licenses.txt) |

The bundle includes these libraries:

| Library | Version | Author | License |
|---|---|---|---|
| [ngraph.forcelayout](https://github.com/anvaka/ngraph.forcelayout) | commit e9430f7 | Andrei Kashcha | MIT |
| [w-gl](https://github.com/anvaka/w-gl) | 0.21.1 | Andrei Kashcha | MIT |
| [amator](https://github.com/anvaka/amator) | 1.1.0 | Andrei Kashcha | MIT |
| [ngraph.merge](https://github.com/anvaka/ngraph.merge) | 1.0.0 | Andrei Kashcha | MIT |
| [ngraph.graph](https://github.com/anvaka/ngraph.graph) | 20.1.2 | Andrei Kashcha | BSD-3-Clause |
| [ngraph.events](https://github.com/anvaka/ngraph.events) | 1.4.0, and 1.2.1 nested under w-gl | Andrei Kashcha | BSD-3-Clause |
| [ngraph.random](https://github.com/anvaka/ngraph.random) | 1.2.0 | Andrei Kashcha | BSD-3-Clause |
| [gl-matrix](https://github.com/toji/gl-matrix) | 3.4.4 (via w-gl) | Brandon Jones, Colin MacKenzie IV | MIT |
| [bezier-easing](https://github.com/gre/bezier-easing) | 2.1.0 (via w-gl) | Gaëtan Renaudeau | MIT |

When updating the bundle, update all four together: `vivagraph.min.js`, `vivagraph.LICENSE.txt` (the
new release's `LICENSE` + `THIRD-PARTY-NOTICES.md`), `vivagraph.bundled-licenses.txt` (each bundled
library's license at the version the release's `package-lock.json` resolves), and this file (version and
table).
