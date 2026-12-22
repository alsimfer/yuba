# Yuba Specification

## Goal
Build a standalone, offline-first OpenTofu/Terraform static HCL evaluator and interactive diagram visualizer that:
1. Matches real OpenTofu (`tofu`) evaluation byte-for-byte on offline `terraform_data` configs (**Hard Bar 1**).
2. Scales its own constraint-based hierarchical layout engine strictly linearly **O(N)** up to **100,000 nodes** across Modules & Network views and 6 adversarial shapes (**Hard Bar 2**).
3. Never executes HCL source code, never makes runtime network calls from generated HTML, and never leaks `sensitive` values into output JSON or HTML (unmarked secrets are redacted as a safety net).
4. Opens many infrastructures from one local page, each under a readable, bookmarkable URL (`yuba serve` hub).

## Architecture
- **Python static evaluator (`src/yuba/`)**:
  - `hcl_parser.py` + `ast_nodes.py`: pure-Python HCL2 + JSON recursive-descent parser with exact spans, comment extraction, chained right-associative conditionals, scientific notation, heredocs with trailing spaces on closing markers, `"$${${x}}"` escapes, and `%{if}`/`%{for}` directives with `~` chomping.
  - `values.py` + `functions.py`: `TValue` runtime tracking `unknown`, `sensitive`, and exact value-flow `refs`, plus 130+ OpenTofu functions with sandboxed filesystem access.
  - `loader.py` + `remote.py`: `.tofu` over `.tf` precedence, `_override` merging (ignoring `lifecycle.enabled` in overrides), `tfvars` loading, `yuba.values.json`, local `.terraform/modules` reuse, and `--fetch` git/registry/archive resolution into `~/.cache/yuba` with path-traversal guards.
  - `evaluator.py`: demand-driven per-value memoized evaluation (resolves cross-module reference cycles), `count`/`for_each`/nested `dynamic`/`lifecycle.enabled`, variable `type` coercion with `optional(T, default)`, exact value-flow edges, static ordering edges, and full resource/module metadata.
  - `semantic.py` + `rules/aws.json`: declarative semantic rules (placement, routing, permissions, security, storage, traffic with port/protocol, literal matching with ambiguity notes), synthetic `Internet` (`0.0.0.0/0` / `::/0`) node, Network hierarchy (`Region → VPC → Subnet Tier → Category`), and persistent `yuba.links.json` / `yuba.layout.json` with `moved` tracking and conflict detection.
  - `redact.py`: redaction of unmarked secrets by name, resource type, text pattern and value flow, applied to payload values only.
  - `recent.py` + `hub.py` + `templates/hub.html`: recent list, readable slugs, landing page and per-diagram API (`/api/d/<slug>/…`).
  - `diff.py`, `schema.py`, `render.py`, `server.py`, `cli.py`: versioned JSON schema (`1.0`), `yuba diff` (added/removed/changed/moved), single-file HTML bundling, local persistence server (`127.0.0.1:8765`), and CLI.
- **Frontend (`frontend/`, TypeScript + Vite singlefile + Canvas 2D)**:
  - `src/layout/engine.ts`: strictly O(N + E) hierarchical constraint layout with iterative tree traversals, `Top`/`Center`/`Bottom` slots, O(K) doubly-linked `leftOf` relative placement, and group collapsing.
  - `src/canvas/renderer.ts`: HiDPI Canvas 2D with frustum culling, LOD, strict `Edges = None` (zero lines drawn even for selected node), upstream blue / downstream purple / traffic orange palette, blast radius & variable reachability dimming, and diff colors.
  - `src/app.ts` + `src/export/export.ts`: wide search dropdown, filter popover, root/module Variables inspector, custom link drawing, undo/redo (`Ctrl+Z`/`Ctrl+Y`), 2.5s auto-dismiss lower-left save toast (sticky with retry on failure), shareable URL hash, and SVG/PNG/JSON export.
- **Verification (`src/yuba_verify/`)**:
  - `generate.py`, `oracle.py`, `bars.py`: two-output generator (`tofu` + exact-count `aws`), safe offline OpenTofu oracle with var/local output injection, fault-injection `prove`, offline `remote` test, `corpus` test, and scenarios `1..10`.

## Decisions
- **Root input from a URL** (2026-12-21): `dir` may be a git or archive URL; naming it is the request to download it. Child
  modules still need `--fetch`. Git runs non-interactively with `ext::`/`fd::` transports disabled, option-like URLs and refs
  refused, clones and extractions land in a scratch dir and are renamed into the cache, so an interrupted fetch is never reused.
- **File access of modules**: functions read inside the root and inside the calling module's own tree (a local `../shared` or a
  downloaded package); `.terraform/modules/modules.json` may only point inside `.terraform/modules`.
- **Sensitive containers**: a sensitive map hides all its tags; a sensitive `for_each` yields one `["*"]` placeholder instance
  plus an error diagnostic (OpenTofu rejects it), so no secret ends up in an address.
- **`moved` scope**: a `moved` block on a module or whole resource also moves every address below it (links, layout keys, diff).
- **`yuba serve` writes**: only same-origin `application/json` POSTs with a loopback `Host` (CSRF and DNS-rebinding guard),
  bodies up to 8 MiB, validated before an atomic write.
- **Edges = None** dims nothing on selection: no relation is shown at all, not even as dimming.
- **One palette per theme** (2026-12-22): canvas, SVG and PNG take every colour from `getThemePalette()` in
  `src/canvas/theme.ts`; a share link carries `theme=` only when the sender chose a theme instead of following the system.
- **Quiet edges, spotlight on focus** (2026-12-22): `src/canvas/edges.ts` gives every edge a role and one style for canvas, SVG
  and PNG. Ambient edges are 1 px hairlines without arrowhead, label or count width; traffic, custom and diff edges rest one
  step stronger. Hover (card or collapsed group) and selection (card or group border) light their edges. Hover adds to a
  selection instead of replacing it and never recolours its edges. Exports ignore the pointer.
- **Edge flow is a 3 s burst** (2026-12-22, replaces running while highlighted): dashes march at any zoom for 3 s after the
  highlight changes (selection, blast radius, variable, hovered card or collapsed group), then the diagram rests. Time in a
  hidden tab does not count. Above 30 lit edges (merged curves), without lit edges in view, with Edges = None, with reduced
  motion or in a hidden tab no frames are scheduled.
- **Hub** (2026-12-22): `yuba serve` without a directory no longer serves the current directory but the hub; `yuba serve <dir>`
  is unchanged. A GET never downloads or evaluates anything new: `/open` redirects to registered infras and otherwise only
  fills in the form; opening, removing and re-evaluating are same-origin JSON POSTs. Credentials given in a URL stay in the
  memory of the running hub; the recent list, responses, errors and the cached clone hold the URL without them.
- **Redaction of unmarked secrets** (2026-12-22): done while building the payload, never on `TValue`s, so value-flow edges,
  semantic links and the tofu oracle see the real values. A value derived from a secret-named scalar loses the secret, or is
  hidden completely when the secret is no longer recognisable in it (encoded, hashed), as OpenTofu does for marked values.
  Unknown markers, ARNs and booleans stay visible under secret names. `sensitiveAttrs` lists paths; `user_data.*` means a part.
- **Deterministic output** (2026-12-22): `--deterministic` promises identical bytes for unchanged input across runs and checkout
  locations, so nothing in it may depend on time, set order or absolute paths: `path.cwd` and `abspath()` give paths relative to
  the root, `pathexpand()` keeps `~`, `plantimestamp()` is unknown. Without the flag these follow OpenTofu. Exception: `path.module`
  of a module downloaded by `--fetch` is relative to the cache.
- **Distribution** (2026-12-22): MIT licence; wheel and sdist on PyPI through Trusted Publishing, PyInstaller binaries on GitHub
  Releases, both from one `v*` tag. `yuba_verify` stays out of the wheel. Packaged files are found through `paths.package_dir()`.
- **Consequence for `yuba diff`**: a changed secret is not reported as a change, because both sides show `(sensitive)`.
