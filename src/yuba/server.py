"""Local HTTP server for `yuba serve` with live layout/link persistence."""

from __future__ import annotations

import ipaddress
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from yuba.evaluator import Evaluator
from yuba.favicon import favicon
from yuba.recent import record_opened
from yuba.redact import redact_text
from yuba.render import render_html
from yuba.schema import build_graph_payload
from yuba.semantic import (
    normalize_user_layout,
    normalize_user_links,
    save_user_layout,
    save_user_links,
)

DIAGRAM_WRITES = ("/api/layout", "/api/links", "/api/reload")
MAX_BODY_BYTES = 8 * 1024 * 1024
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}


class BadRequest(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_only(value: str) -> str:
    """`example.com:8765` -> `example.com`, `[::1]:8765` -> `[::1]`."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[: value.find("]") + 1] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class YubaServerState:
    def __init__(
        self,
        root_dir: Path,
        *,
        var_files: list[Path] | None = None,
        cli_vars: dict[str, str] | None = None,
        values_file: Path | None = None,
        fetch: bool = False,
        name: str = "",
    ) -> None:
        self.name = name  # shown instead of the directory name, which is a hash for a cached clone
        self.root_dir = root_dir.resolve()
        self.var_files = var_files or []
        self.cli_vars = cli_vars or {}
        self.values_file = values_file
        self.fetch = fetch
        self.bind_host = "127.0.0.1"
        self._lock = threading.RLock()
        self._payload: dict[str, Any] | None = None

    def evaluate(self) -> dict[str, Any]:
        with self._lock:
            ev = Evaluator(
                self.root_dir,
                var_files=self.var_files,
                cli_vars=self.cli_vars,
                values_file=self.values_file,
                fetch=self.fetch,
            ).evaluate()
            payload = build_graph_payload(ev)
            if self.name:
                payload["meta"]["rootName"] = self.name
            self._payload = payload
            return payload

    def get_payload(self) -> dict[str, Any]:
        with self._lock:
            return self._payload if self._payload is not None else self.evaluate()

    def save_layout(self, layout: dict[str, Any]) -> Path:
        with self._lock:
            saved = save_user_layout(self.root_dir, layout)
            if self._payload is not None:
                self._payload["layout"] = layout
            return saved

    def save_links(self, links: list[dict[str, Any]]) -> Path:
        with self._lock:
            return save_user_links(self.root_dir, links)


def error_message(exc: BaseException) -> str:
    """Text for a response: errors may quote a source URL or a value."""
    return redact_text(str(exc) or type(exc).__name__)


class LocalHandler(BaseHTTPRequestHandler):
    """Request checks and responses shared by the single-diagram server and the hub."""

    def bound_host(self) -> str:
        raise NotImplementedError

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, code: int, ctype: str, raw: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype if ctype.startswith("image/") else f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in {"Cache-Control": "no-store", **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _send_json(self, code: int, obj: Any) -> None:
        self._send(code, "application/json", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _send_html(self, code: int, html: str, headers: dict[str, str] | None = None) -> None:
        self._send(
            code,
            "text/html",
            html.encode("utf-8"),
            {"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", **(headers or {})},
        )

    def _send_favicon(self, ctype: str, raw: bytes) -> None:
        self._send(200, ctype, raw, {"Cache-Control": "public, max-age=86400"})

    def _check_host(self) -> None:
        """Refuse DNS-rebinding requests: the Host header must name the address we are bound to."""
        bound = _host_only(self.bound_host())
        if not is_loopback_host(bound):
            return  # explicitly exposed with --host; the startup warning covers it
        host = _host_only(self.headers.get("Host", ""))
        if not is_loopback_host(host):
            raise BadRequest(403, "unexpected Host header")

    def _check_same_origin(self) -> None:
        """Writes must come from our own page: block cross-site form/fetch posts (CSRF)."""
        origin = self.headers.get("Origin")
        if origin is not None:
            parsed = urlparse(origin)
            host_hdr = self.headers.get("Host", "").strip().lower()
            if origin == "null" or parsed.netloc.lower() != host_hdr:
                raise BadRequest(403, "cross-origin request refused")
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            raise BadRequest(403, "cross-site request refused")
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise BadRequest(415, "Content-Type must be application/json")

    def _read_json_body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise BadRequest(400, "invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise BadRequest(413, f"body must be at most {MAX_BODY_BYTES} bytes")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BadRequest(400, f"invalid JSON: {exc}") from exc

    def _diagram_write(self, state: YubaServerState, action: str, body: Any) -> None:
        """`layout`, `links` or `reload` for one diagram."""
        if action == "layout":
            try:
                layout = normalize_user_layout(body)
            except ValueError as exc:
                raise BadRequest(400, str(exc)) from exc
            saved = state.save_layout(layout)
            self._send_json(200, {"ok": True, "file": saved.name})
            return
        if action == "links":
            try:
                links = normalize_user_links(body.get("links") if isinstance(body, dict) else body)
            except ValueError as exc:
                raise BadRequest(400, str(exc)) from exc
            saved = state.save_links(links)
            payload = state.evaluate()
            self._send_json(
                200,
                {
                    "ok": True,
                    "file": saved.name,
                    "semanticEdges": payload["edges"]["semantic"],
                    "linkConflicts": payload["linkConflicts"],
                    "userLinks": payload["userLinks"],
                },
            )
            return
        self._send_json(200, state.evaluate())


def make_handler(state: YubaServerState) -> type[BaseHTTPRequestHandler]:
    class Handler(LocalHandler):
        def bound_host(self) -> str:
            return state.bind_host

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            try:
                self._check_host()
                if path in ("/", "/index.html"):
                    self._send_html(200, render_html(state.get_payload(), mode="server"))
                elif icon := favicon(path):
                    self._send_favicon(*icon)
                elif path == "/api/graph":
                    self._send_json(200, state.evaluate())
                elif path == "/api/health":
                    self._send_json(200, {"ok": True, "root": str(state.root_dir)})
                else:
                    self._send_json(404, {"error": "not found"})
            except BadRequest as exc:
                self._send_json(exc.status, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": error_message(exc)})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path not in DIAGRAM_WRITES:
                self._send_json(404, {"error": "not found"})
                return
            try:
                self._check_host()
                self._check_same_origin()
                self._diagram_write(state, path.removeprefix("/api/"), self._read_json_body())
            except BadRequest as exc:
                self._send_json(exc.status, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": error_message(exc)})

    return Handler


def serve_until_interrupted(server: ThreadingHTTPServer) -> None:
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped Yuba server.")
    finally:
        server.server_close()


def run_server(
    root_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    var_files: list[Path] | None = None,
    cli_vars: dict[str, str] | None = None,
    values_file: Path | None = None,
    fetch: bool = False,
    source: str | None = None,
) -> None:
    """Serve one infra. `source` is what the user named (a path or URL), for the hub's recent list."""
    state = YubaServerState(
        root_dir,
        var_files=var_files,
        cli_vars=cli_vars,
        values_file=values_file,
        fetch=fetch,
    )
    state.bind_host = host
    if not is_loopback_host(host):
        print(
            f"WARNING: binding to {host} exposes the diagram and lets anyone who can reach this address "
            "overwrite yuba.links.json / yuba.layout.json. Use 127.0.0.1 unless you mean it.",
            file=sys.stderr,
        )
    payload = state.evaluate()
    record_opened(
        source or str(root_dir), state.root_dir, payload, var_files=var_files, values_file=values_file, fetch=fetch
    )
    counts = payload["meta"]["counts"]
    server = ThreadingHTTPServer((host, port), make_handler(state))
    print(
        f"Yuba serving {root_dir} at http://{host}:{server.server_address[1]} "
        f"({counts['nodes']} nodes, {counts['modules']} modules, {counts['valueFlowEdges']} value-flow edges)"
    )
    serve_until_interrupted(server)
