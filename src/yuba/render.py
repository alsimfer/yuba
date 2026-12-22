"""Self-contained single-file HTML renderer for Yuba diagrams."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from yuba.paths import package_dir

ASSETS_DIR = package_dir() / "assets"
BUNDLE_PATH = ASSETS_DIR / "index.html"
DATA_PLACEHOLDER = "/*__YUBA_DATA__*/null"
MODE_PLACEHOLDER = "/*__YUBA_MODE__*/\"static\""
API_BASE_PLACEHOLDER = "/*__YUBA_API_BASE__*/\"/api\""
HUB_URL_PLACEHOLDER = "/*__YUBA_HUB_URL__*/null"


_SCRIPT_ESCAPES = {
    ord("<"): "\\u003c",
    ord(">"): "\\u003e",
    ord("&"): "\\u0026",
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON for an inline <script>: no `<`, `>`, `&` or JS line separators survive literally.

    `<` only occurs inside JSON strings, where `\\u003c` is an equivalent escape, so `</script>`,
    `<!--` and `<script` can never end or re-open the script element.
    """
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return raw.translate(_SCRIPT_ESCAPES)


def render_html(
    payload: dict[str, Any], *, mode: str = "static", api_base: str = "/api", hub_url: str | None = None
) -> str:
    """Embed graph JSON payload into the built singlefile frontend HTML.

    In the hub, `api_base` scopes saves to one diagram and `hub_url` adds a link back to the list.
    """
    if not BUNDLE_PATH.is_file():
        raise FileNotFoundError(
            f"Frontend bundle not built at {BUNDLE_PATH}. Run `npm --prefix frontend run build` (or `make setup`)."
        )
    template = BUNDLE_PATH.read_text(encoding="utf-8")
    data_js = _safe_json_for_script(payload)
    if mode not in ("static", "server"):
        raise ValueError(f"unknown render mode: {mode!r}")
    mode_js = json.dumps(mode)

    if DATA_PLACEHOLDER in template and MODE_PLACEHOLDER in template:
        # Mode first: the data may be large and must never be scanned for placeholders.
        html = template.replace(MODE_PLACEHOLDER, mode_js, 1)
        html = html.replace(API_BASE_PLACEHOLDER, _safe_json_for_script(api_base), 1)
        html = html.replace(HUB_URL_PLACEHOLDER, _safe_json_for_script(hub_url), 1)
        html = html.replace(DATA_PLACEHOLDER, data_js, 1)
    else:
        inject = (
            f"<script>window.__YUBA_DATA__={data_js};window.__YUBA_MODE__={mode_js};"
            f"window.__YUBA_API_BASE__={_safe_json_for_script(api_base)};"
            f"window.__YUBA_HUB_URL__={_safe_json_for_script(hub_url)};</script>"
        )
        if "</head>" in template:
            html = template.replace("</head>", inject + "</head>", 1)
        else:
            html = inject + template
    return html


def write_diagram_html(payload: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    html = render_html(payload, mode="static")
    output_path.write_text(html, encoding="utf-8", newline="\n")
    return output_path
