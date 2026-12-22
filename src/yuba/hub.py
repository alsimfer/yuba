"""`yuba serve` without a directory: a landing page over many infras, each at a readable URL `/d/<slug>`."""

from __future__ import annotations

import os
import secrets
import sys
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from yuba.favicon import favicon
from yuba.loader import _select_module_files
from yuba.paths import package_dir
from yuba.recent import (
    RecentRegistry,
    clean_source,
    describe,
    discover_var_files,
    is_url_source,
    normalize_var_files,
    payload_counts,
)
from yuba.redact import REDACTED, redact_text
from yuba.remote import resolve_root_dir
from yuba.render import _safe_json_for_script, render_html
from yuba.server import (
    BadRequest,
    LocalHandler,
    YubaServerState,
    error_message,
    is_loopback_host,
    serve_until_interrupted,
)

HUB_PAGE = package_dir() / "templates" / "hub.html"
MAX_SESSIONS = 8
MAX_VAR_FILES = 20


def diagram_url(slug: str) -> str:
    return f"/d/{quote(slug)}"


class HubState:
    """Open infras by slug. Only the recent list is persisted; evaluated graphs are kept for a few of them."""

    def __init__(self, registry: RecentRegistry | None = None) -> None:
        self.registry = registry or RecentRegistry()
        self.bind_host = "127.0.0.1"
        self._sessions: OrderedDict[str, YubaServerState] = OrderedDict()
        # Sources given with credentials, for re-opening while this process runs. Never written or sent.
        self._private_sources: dict[str, str] = {}
        self._lock = threading.Lock()
        self._open_lock = threading.Lock()  # one download/evaluation of a new infra at a time

    def open(
        self,
        source: str,
        *,
        var_files: list[str] | None = None,
        values_file: str = "",
        fetch: bool = False,
        cli_vars: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve (this may download), evaluate and record an infra; returns its recent-list entry."""
        return self._open(source, var_files or [], values_file, fetch, cli_vars)[0]

    def _open(
        self, source: str, var_files: list[str], values_file: str, fetch: bool, cli_vars: dict[str, str] | None
    ) -> tuple[dict[str, Any], YubaServerState]:
        source = source.strip()
        if not source:
            raise ValueError("enter a directory or a repository URL")
        with self._open_lock:
            root = resolve_root_dir(source)
            files = normalize_var_files(root, var_files)
            missing = [f for f in files if not (root / f).is_file()]
            if missing:
                available = ", ".join(discover_var_files(root)) or "none"
                raise ValueError(f"var file not found: {', '.join(missing)} (available: {available})")
            values_path = Path(values_file).expanduser().resolve() if values_file else None
            if values_path is not None and not values_path.is_file():
                raise ValueError(f"values file not found: {values_file}")
            if not any(_select_module_files(root)):
                raise ValueError(f"no .tf or .tofu files in {clean_source(source)}")
            state = YubaServerState(
                root,
                var_files=[root / f for f in files],
                cli_vars=cli_vars,
                values_file=values_path,
                fetch=fetch,
                name=describe(clean_source(source), files)[1],
            )
            payload = state.evaluate()
            entry = self.registry.record(
                source,
                var_files=files,
                values_file=str(values_path or ""),
                fetch=fetch,
                counts=payload_counts(payload),
            )
        slug = str(entry["slug"])
        with self._lock:
            self._sessions[slug] = state
            self._sessions.move_to_end(slug)
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
            if entry["source"] != source and is_url_source(source):
                self._private_sources[slug] = source
        return entry, state

    def session(self, slug: str) -> YubaServerState:
        """The evaluated infra of a registered slug; evaluates it when it is not in memory."""
        entry = self.registry.get(slug)
        if entry is None:
            raise BadRequest(404, f"no infra named {slug!r} in the recent list")
        with self._lock:
            state = self._sessions.get(slug)
            if state is not None:
                self._sessions.move_to_end(slug)
                return state
            source = self._private_sources.get(slug, entry["source"])
        return self._open(source, entry["varFiles"], entry["valuesFile"], entry["fetch"], None)[1]

    def touch(self, slug: str, state: YubaServerState) -> None:
        entry = self.registry.get(slug)
        if entry is not None:
            self.registry.record(
                entry["source"],
                var_files=entry["varFiles"],
                values_file=entry["valuesFile"],
                fetch=entry["fetch"],
                counts=payload_counts(state.get_payload()),
            )

    def remove(self, slug: str) -> bool:
        with self._lock:
            self._sessions.pop(slug, None)
            self._private_sources.pop(slug, None)
        return self.registry.remove(slug)


def render_hub_page(
    entries: list[dict[str, Any]], *, prefill: dict[str, Any] | None = None, error: str = "", nonce: str = ""
) -> str:
    data = {
        "recent": [{**e, "url": diagram_url(e["slug"])} for e in entries],
        "prefill": prefill,
        "error": error,
    }
    html = HUB_PAGE.read_text(encoding="utf-8").replace("__YUBA_NONCE__", nonce)
    return html.replace("/*__YUBA_HUB_DATA__*/null", _safe_json_for_script(data), 1)


def _text_field(body: dict[str, Any], key: str) -> str:
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
        raise BadRequest(400, f"{key} must be a string")
    return value.strip()


def _var_files_field(body: dict[str, Any]) -> list[str]:
    value = body.get("varFiles", [])
    if not isinstance(value, list) or len(value) > MAX_VAR_FILES:
        raise BadRequest(400, f"varFiles must be a list of at most {MAX_VAR_FILES} paths")
    if not all(isinstance(v, str) and len(v) <= 4096 and "\x00" not in v for v in value):
        raise BadRequest(400, "varFiles must be a list of paths")
    return [v.strip() for v in value if v.strip()]


def make_hub_handler(hub: HubState) -> type[BaseHTTPRequestHandler]:
    class HubHandler(LocalHandler):
        def bound_host(self) -> str:
            return hub.bind_host

        def _send_hub(self, code: int = 200, *, prefill: dict[str, Any] | None = None, error: str = "") -> None:
            nonce = secrets.token_urlsafe(16)
            csp = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; img-src data:; "
                "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            )
            html = render_hub_page(hub.registry.entries(), prefill=prefill, error=error, nonce=nonce)
            self._send_html(code, html, {"Content-Security-Policy": csp})

        def _get_diagram(self, slug: str) -> None:
            try:
                state = hub.session(slug)
                payload = state.get_payload()
                hub.touch(slug, state)
            except BadRequest as exc:
                self._send_hub(exc.status, error=str(exc))
                return
            except Exception as exc:
                entry = hub.registry.get(slug)
                self._send_hub(500, prefill=_prefill_entry(entry) if entry else None, error=error_message(exc))
                return
            self._send_html(200, render_html(payload, mode="server", api_base=f"/api/d/{quote(slug)}", hub_url="/"))

        def _get_open(self, query: str) -> None:
            """Links may come from anywhere: a registered infra opens, anything new only fills in the form."""
            params = parse_qs(query)
            source = params.get("source", [""])[0].strip()
            if not source or len(source) > 4096:
                self._send_hub(400, error="the link names no source")
                return
            fetch = params.get("fetch", ["0"])[0].lower() in ("1", "true", "yes", "on")
            shown = clean_source(source)
            files = [f for f in params.get("var_file", []) if f.strip()][:MAX_VAR_FILES]
            files = [os.path.normpath(f) for f in files] if is_url_source(source) else normalize_var_files(Path(shown), files)
            entry = hub.registry.find(source, files)
            # Turning on `fetch` would start downloads, so that needs the confirmation too.
            if entry is not None and (entry["fetch"] or not fetch):
                self._send(303, "text/plain", b"", {"Location": diagram_url(entry["slug"])})
                return
            prefill = {
                "source": shown,
                "varFiles": files,
                "fetch": fetch,
                "credentialsRemoved": REDACTED in redact_text(source),
            }
            self._send_hub(200, prefill=prefill)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            path = url.path
            try:
                self._check_host()
                if path in ("/", "/index.html"):
                    self._send_hub()
                elif icon := favicon(path):
                    self._send_favicon(*icon)
                elif path == "/open":
                    self._get_open(url.query)
                elif path.startswith("/d/"):
                    self._get_diagram(unquote(path.removeprefix("/d/")).strip("/"))
                elif path == "/api/hub/recent":
                    self._send_json(200, {"entries": [{**e, "url": diagram_url(e["slug"])} for e in hub.registry.entries()]})
                elif path == "/api/health":
                    self._send_json(200, {"ok": True, "hub": True})
                elif path.startswith("/api/d/") and path.endswith("/graph"):
                    slug = unquote(path.removeprefix("/api/d/").removesuffix("/graph"))
                    self._send_json(200, hub.session(slug).evaluate())
                else:
                    self._send_json(404, {"error": "not found"})
            except BadRequest as exc:
                self._send_json(exc.status, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": error_message(exc)})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                self._check_host()
                self._check_same_origin()
                body = self._read_json_body()
                if path.startswith("/api/d/"):
                    slug, _, action = path.removeprefix("/api/d/").rpartition("/")
                    if action not in ("layout", "links", "reload"):
                        raise BadRequest(404, "not found")
                    slug = unquote(slug)
                    state = hub.session(slug)
                    if action == "reload":
                        payload = state.evaluate()
                        hub.touch(slug, state)  # before the answer: the page reads the new counts next
                        self._send_json(200, payload)
                    else:
                        self._diagram_write(state, action, body)
                    return
                if not isinstance(body, dict):
                    raise BadRequest(400, "body must be a JSON object")
                if path == "/api/hub/open":
                    self._open(body)
                elif path == "/api/hub/remove":
                    if not hub.remove(_text_field(body, "slug")):
                        raise BadRequest(404, "not in the recent list")
                    self._send_json(200, {"ok": True})
                elif path == "/api/hub/var-files":
                    source = _text_field(body, "source")
                    root = Path(source).expanduser()
                    known = discover_var_files(root.resolve()) if source and root.is_dir() else []
                    self._send_json(200, {"ok": True, "varFiles": known})
                else:
                    raise BadRequest(404, "not found")
            except BadRequest as exc:
                self._send_json(exc.status, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": error_message(exc)})

        def _open(self, body: dict[str, Any]) -> None:
            source = _text_field(body, "source")
            var_files = _var_files_field(body)
            values_file = _text_field(body, "valuesFile")
            fetch = body.get("fetch", False)
            if not isinstance(fetch, bool):
                raise BadRequest(400, "fetch must be true or false")
            try:
                entry = hub.open(source, var_files=var_files, values_file=values_file, fetch=fetch)
            except (ValueError, OSError) as exc:
                raise BadRequest(400, error_message(exc)) from exc
            url = diagram_url(entry["slug"])
            self._send_json(200, {"ok": True, "slug": entry["slug"], "url": url, "entry": {**entry, "url": url}})

    return HubHandler


def _prefill_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: entry[k] for k in ("source", "varFiles", "valuesFile", "fetch")}


def run_hub(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    source: str | None = None,
    var_files: list[Path] | None = None,
    cli_vars: dict[str, str] | None = None,
    values_file: Path | None = None,
    fetch: bool = False,
) -> None:
    hub = HubState()
    hub.bind_host = host
    if not is_loopback_host(host):
        print(
            f"WARNING: binding the hub to {host} lets anyone who can reach this address open any Terraform directory "
            "and repository this user can read. Use 127.0.0.1 unless you mean it.",
            file=sys.stderr,
        )
    opened = None
    if source is not None:
        opened = hub.open(
            source,
            var_files=[str(f) for f in var_files or []],
            values_file=str(values_file or ""),
            fetch=fetch,
            cli_vars=cli_vars,
        )
    server = ThreadingHTTPServer((host, port), make_hub_handler(hub))
    base = f"http://{host}:{server.server_address[1]}"
    print(f"Yuba hub at {base} ({len(hub.registry.entries())} recent infras)")
    if opened:
        print(f"  {opened['name']}: {base}{diagram_url(opened['slug'])}")
    serve_until_interrupted(server)
