# Yuba — Agent Guide

## Stack & Commands
- Python 3.12+ managed with `uv` (`src/yuba/`, `src/yuba_verify/`, `tests/`).
- TypeScript + Vite (`vite-plugin-singlefile`) frontend in `frontend/`, built into `src/yuba/assets/index.html`.
- Default local server port: `8765` (`http://127.0.0.1:8765`).
- Run `make check` before commits (`build-frontend`, `ruff`, `mypy`, `pytest`, `vitest`).
- Run `make bars` (`bar-tofu` + `bar-layout`) to verify both Hard Bars.

## Non-Negotiable Constraints
- Never execute HCL code or run unvalidated `local-exec`/`external` blocks.
- Sensitive values must never leave the evaluator unredacted into JSON or HTML outputs.
- No Japanese characters in the UI; keep the geometric "Y" connected-nodes logo.
- When `Edges = None`, draw zero edges (even for the currently selected node).
- Keep layout complexity strictly O(N + E) — no pairwise O(N²) passes or recursive tree traversals that overflow on deep modules.
- `--deterministic` output must not depend on time, set/hash order or absolute paths; `tests/test_ci_support.py` compares hash seeds and checkouts.
- Find packaged files with `yuba.paths.package_dir()` (wheel and PyInstaller binary); a new data directory also needs `--add-data` in `make binary`.
- The tab icon is `src/yuba/templates/favicon.svg` plus its 32x32 PNG; `frontend/index.html` and `hub.html` embed both (a test compares them).
- Do not add extra top-level markdown documentation files beyond `AGENTS.md`, `README.md`, `SPEC.md`, and `TODO.md`.
