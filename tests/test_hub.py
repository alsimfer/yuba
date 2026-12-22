"""Recent list, readable slugs, hub endpoints and self-hosted Git URLs."""

from __future__ import annotations

import http.client
import json
import subprocess
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from yuba import cli, hub, remote, server
from yuba.hub import HubState, make_hub_handler
from yuba.recent import MAX_RECENT, RecentRegistry, clean_source, discover_var_files, recent_path
from yuba.remote import parse_module_source, resolve_root_dir
from yuba.render import BUNDLE_PATH

JSON = {"Content-Type": "application/json"}
needs_bundle = pytest.mark.skipif(not BUNDLE_PATH.is_file(), reason="frontend bundle not built")


def _infra(root: Path, *, tfvars: tuple[str, ...] = ()) -> Path:
    root.mkdir(parents=True)
    (root / "main.tf").write_text(
        'variable "env" { default = "dev" }\nresource "aws_vpc" "a" { tags = { Env = var.env } }\n'
        'resource "aws_subnet" "b" { vpc_id = aws_vpc.a.id }\n',
        encoding="utf-8",
    )
    for name in tfvars:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'env = "{path.name.split(".")[0]}"\n', encoding="utf-8")
    return root


class Client:
    def __init__(self, port: int, state: HubState) -> None:
        self.port, self.state = port, state

    def request(self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        raw = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.request(method, path, body=raw, headers=headers if headers is not None else (JSON if method == "POST" else {}))
        resp = conn.getresponse()
        out = resp.status, dict(resp.getheaders()), resp.read().decode()
        conn.close()
        return out

    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
        return self.request("GET", path, headers=headers or {})

    def post(self, path: str, body: Any, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        status, _, text = self.request("POST", path, body, headers)
        return status, json.loads(text)


@pytest.fixture()
def client() -> Iterator[Client]:
    state = HubState()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_hub_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield Client(srv.server_address[1], state)
    finally:
        srv.shutdown()
        srv.server_close()


# -- recent list -------------------------------------------------------------


def test_slugs_are_readable_stable_and_unique(tmp_path: Path) -> None:
    reg = RecentRegistry()
    a = _infra(tmp_path / "one" / "vpc-example")
    b = _infra(tmp_path / "two" / "vpc-example")
    assert reg.record(str(a))["slug"] == "vpc-example"
    region = reg.record(str(a), var_files=["tfvars/staging.tfvars"])
    assert region["slug"] == "vpc-example/staging"
    assert region["name"] == "vpc-example · staging"
    assert reg.record(str(b))["slug"] == "vpc-example-2"
    assert reg.record(str(a), fetch=True)["slug"] == "vpc-example"
    assert [e["slug"] for e in reg.entries()] == ["vpc-example", "vpc-example-2", "vpc-example/staging"]
    assert reg.remove("vpc-example") and not reg.remove("vpc-example")
    assert reg.record(str(b))["slug"] == "vpc-example-2"

    (tmp_path / "repo" / ".git").mkdir(parents=True)
    assert reg.record(str(_infra(tmp_path / "repo" / "envs" / "prod")))["slug"] == "repo/envs/prod"
    assert reg.record("https://git.example.com/g/sub/prod-infra//envs/qa?ref=v1")["slug"] == "prod-infra/envs/qa"
    assert reg.record("git@git.example.com:g/infra-x.git")["slug"] == "infra-x"
    assert reg.record("https://example.com/dl/bundle.tar.gz")["slug"] == "bundle"


def test_recent_file_is_bounded_scrubbed_and_survives_corruption(tmp_path: Path) -> None:
    reg = RecentRegistry()
    assert reg.path == recent_path()
    for i in range(MAX_RECENT + 5):
        reg.record(f"https://bob:hunter2@git.example.com/g/repo{i}?ref=v1&token=hunter3")
    entries = reg.entries()
    assert len(entries) == MAX_RECENT and entries[0]["slug"] == f"repo{MAX_RECENT + 4}"
    text = reg.path.read_text(encoding="utf-8")
    assert "hunter" not in text and "bob" not in text and "https://git.example.com/g/repo9?ref=v1" in text

    reg.path.write_text('{"entries": [1, {"slug": "x"}, {"slug": "ok", "source": "https://u:p@h/a/b", "counts": 3}]}', encoding="utf-8")
    assert [(e["slug"], e["source"]) for e in reg.entries()] == [("ok", "https://h/a/b")]
    reg.path.write_text("{broken", encoding="utf-8")
    assert reg.entries() == []
    reg.record("https://git.example.com/g/new")
    assert len(reg.entries()) == 1


def test_same_location_spelled_differently_is_one_entry() -> None:
    reg = RecentRegistry()
    first = reg.record("https://gitlab.example.com/g/repo/-/tree/main/envs/prod?ref_type=heads")
    assert reg.find("git::https://gitlab.example.com/g/repo.git//envs/prod?ref=main", []) == first
    assert reg.find("https://gitlab.example.com/g/repo//envs/prod?ref=other", []) is None
    assert reg.find("https://gitlab.example.com/g/repo//envs/prod?ref=main", ["x.tfvars"]) is None


def test_concurrent_records_are_not_lost() -> None:
    threads = [threading.Thread(target=lambda i=i: RecentRegistry().record(f"https://h.example/g/r{i}")) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(RecentRegistry().entries()) == 20


def test_var_file_discovery(tmp_path: Path) -> None:
    root = _infra(
        tmp_path / "r",
        tfvars=("prod.tfvars", "terraform.tfvars", "x.auto.tfvars", "tfvars/a.tfvars", "environments/qa/b.tfvars.json", "a/b/c/deep.tfvars", ".terraform/no.tfvars"),
    )
    assert discover_var_files(root) == ["environments/qa/b.tfvars.json", "prod.tfvars", "tfvars/a.tfvars"]


# -- CLI ---------------------------------------------------------------------


@needs_bundle
def test_cli_records_and_chooses_between_hub_and_single_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _infra(tmp_path / "tf-a", tfvars=("prod.tfvars",))
    assert cli.main(["diagram", str(root), "--var-file", str(root / "prod.tfvars"), "-o", str(tmp_path / "o.html")]) == 0
    entry = RecentRegistry().entries()[0]
    assert (entry["slug"], entry["varFiles"], entry["counts"]) == ("tf-a/prod", ["prod.tfvars"], {"nodes": 2, "modules": 1, "edges": 1})

    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(cli, "run_hub", lambda **kw: calls.append(("hub", kw["source"])))
    monkeypatch.setattr(cli, "run_server", lambda root_dir, **kw: calls.append(("single", root_dir)))
    assert cli.main(["serve"]) == 0
    assert cli.main(["serve", "--hub", str(root)]) == 0
    assert cli.main(["serve", str(root)]) == 0
    assert calls == [("hub", None), ("hub", str(root)), ("single", root.resolve())]
    assert cli.main(["serve", "--var-file", "x.tfvars"]) == 2
    assert cli.main(["diagram", "ftp://u:hunter2@h/x"]) == 2
    assert "hunter2" not in capsys.readouterr().err


@needs_bundle
def test_serving_one_directory_records_it_and_keeps_the_plain_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _infra(tmp_path / "tf-single")
    pages: list[str] = []

    def _probe(srv: ThreadingHTTPServer) -> None:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("GET", "/")
        pages.append(conn.getresponse().read().decode())
        srv.shutdown()
        srv.server_close()

    monkeypatch.setattr(server, "serve_until_interrupted", _probe)
    server.run_server(root, port=0)
    assert '__YUBA_API_BASE__ = "/api"' in pages[0] and "__YUBA_HUB_URL__ = null" in pages[0]
    assert RecentRegistry().entries()[0]["slug"] == "tf-single"


# -- hub endpoints -----------------------------------------------------------


def test_landing_page_lists_recent_infras_safely(client: Client, tmp_path: Path) -> None:
    status, headers, html = client.get("/")
    assert status == 200 and '"recent":[]' in html
    assert "script-src 'nonce-" in headers["Content-Security-Policy"] and headers["X-Frame-Options"] == "DENY"
    client.state.registry.record("https://git.example.com/g/x//a</script><script>alert(1)")
    html = client.get("/")[2]
    assert "<script>alert(1)" not in html
    assert json.loads(client.get("/api/hub/recent")[2])["entries"][0]["source"].startswith("https://git.example.com/g/x")


@needs_bundle
def test_open_then_browse_save_reload_and_remove(client: Client, tmp_path: Path) -> None:
    root = _infra(tmp_path / "vpc-example", tfvars=("tfvars/staging.tfvars",))
    assert client.post("/api/hub/var-files", {"source": str(root)}) == (200, {"ok": True, "varFiles": ["tfvars/staging.tfvars"]})
    status, data = client.post("/api/hub/open", {"source": str(root), "varFiles": ["tfvars/staging.tfvars"], "fetch": False})
    assert status == 200 and data["ok"] and data["slug"] == "vpc-example/staging" and data["url"] == "/d/vpc-example/staging"
    assert data["entry"]["counts"]["nodes"] == 2

    status, _, html = client.get(data["url"])
    assert status == 200
    assert '__YUBA_API_BASE__ = "/api/d/vpc-example/staging"' in html and '__YUBA_HUB_URL__ = "/"' in html
    assert "vpc-example · staging" in html

    api = "/api/d/vpc-example/staging"
    graph = json.loads(client.get(f"{api}/graph")[2])
    assert next(n for n in graph["nodes"] if n["id"] == "aws_vpc.a")["tags"] == {"Env": "staging"}
    assert client.post(f"{api}/layout", {"constraints": {"aws_vpc.a": {"slot": "top"}}})[0] == 200
    assert json.loads((root / "yuba.layout.json").read_text())["constraints"] == {"aws_vpc.a": {"slot": "top"}}
    status, links = client.post(f"{api}/links", {"links": [{"id": "user:1", "source": "aws_vpc.a", "target": "aws_subnet.b"}]})
    assert status == 200 and links["userLinks"]

    (root / "more.tf").write_text('resource "aws_vpc" "c" {}\n', encoding="utf-8")
    assert client.post(f"{api}/reload", {})[1]["meta"]["counts"]["nodes"] == 3
    assert client.state.registry.entries()[0]["counts"]["nodes"] == 3

    assert client.post("/api/hub/remove", {"slug": data["slug"]}) == (200, {"ok": True})
    assert client.post("/api/hub/remove", {"slug": data["slug"]})[0] == 404
    assert client.get(data["url"])[0] == 404 and client.get(f"{api}/graph")[0] == 404
    assert root.is_dir()


@needs_bundle
def test_bookmark_works_after_a_restart(client: Client, tmp_path: Path) -> None:
    root = _infra(tmp_path / "infra-x")
    RecentRegistry().record(str(root))
    assert client.get("/d/infra-x")[0] == 200
    (root / "main.tf").unlink()
    client.state._sessions.clear()
    status, _, html = client.get("/d/infra-x")
    assert status == 500 and "no .tf or .tofu files" in html and '"prefill":{' in html


def test_open_link_never_fetches_or_evaluates_new_sources(client: Client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("GET /open must not resolve a source")

    root = _infra(tmp_path / "tf-known")
    client.state.registry.record(str(root), var_files=["p.tfvars"])
    client.state.registry.record("https://git.example.com/g/known?ref=main")
    monkeypatch.setattr(hub, "resolve_root_dir", _forbidden)
    monkeypatch.setattr(remote, "_git", _forbidden)

    status, headers, _ = client.get(f"/open?source={quote(str(root))}&var_file=p.tfvars")
    assert (status, headers["Location"]) == (303, "/d/tf-known/p")
    assert client.get("/open?source=" + quote("https://git.example.com/g/known/-/tree/main"))[1]["Location"] == "/d/known"
    # Asking for downloads the entry was not opened with needs the click as well.
    assert client.get("/open?fetch=1&source=" + quote("https://git.example.com/g/known?ref=main"))[0] == 200

    before = client.state.registry.entries()
    status, _, html = client.get("/open?fetch=1&var_file=a/x.tfvars&source=" + quote("https://eve:hunter2@evil.example/g/r.git"))
    assert status == 200 and "hunter2" not in html
    assert '"source":"https://evil.example/g/r.git","varFiles":["a/x.tfvars"],"fetch":true,"credentialsRemoved":true' in html
    assert client.state.registry.entries() == before
    assert client.get("/open")[0] == 400


def test_hub_writes_refuse_cross_site_and_rebinding(client: Client, tmp_path: Path) -> None:
    root = _infra(tmp_path / "tf-a")
    good = {"source": str(root)}
    for path, body in (("/api/hub/open", good), ("/api/hub/remove", {"slug": "tf-a"}), ("/api/hub/var-files", good), ("/api/d/tf-a/reload", {})):
        assert client.post(path, body, {**JSON, "Origin": "https://evil.example"})[0] == 403
        assert client.post(path, body, {**JSON, "Origin": "null"})[0] == 403
        assert client.post(path, body, {**JSON, "Sec-Fetch-Site": "cross-site"})[0] == 403
        assert client.post(path, body, {**JSON, "Host": "evil.example:80"})[0] == 403
        assert client.post(path, body, {"Content-Type": "text/plain"})[0] == 415
    for path in ("/", "/open?source=x", "/d/tf-a", "/api/hub/recent"):
        assert client.get(path, {"Host": "evil.example"})[0] == 403
    assert client.state.registry.entries() == []


def test_open_rejects_bad_input(client: Client, tmp_path: Path) -> None:
    root = _infra(tmp_path / "tf-a", tfvars=("prod.tfvars",))
    empty = tmp_path / "empty"
    empty.mkdir()
    cases: list[tuple[Any, str]] = [
        ({"source": ""}, "enter a directory"),
        ({"source": 3}, "must be a string"),
        ({"source": str(root), "varFiles": "prod.tfvars"}, "must be a list"),
        ({"source": str(root), "varFiles": ["nope.tfvars"]}, "available: prod.tfvars"),
        ({"source": str(root), "valuesFile": "/nope.json"}, "values file not found"),
        ({"source": str(root), "fetch": "yes"}, "fetch must be"),
        ({"source": str(empty)}, "no .tf or .tofu files"),
        ({"source": "x" * 3000}, ""),
        ({"source": "ext::sh -c id"}, "not a git or archive URL"),
        ({"source": "git::https://u:hunter2@h.invalid/a b"}, "unsafe"),
        ([1], "JSON object"),
    ]
    for body, message in cases:
        status, data = client.post("/api/hub/open", body)
        assert status == 400 and message in data["error"] and "hunter2" not in data["error"], body
    assert client.post("/api/hub/nope", {})[0] == 404
    assert client.post("/api/d/tf-a/nope", {})[0] == 404
    assert client.state.registry.entries() == []


# -- git URLs ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "url", "ref", "subdir"),
    [
        ("https://gitlab.example.com/group/repo/-/tree/main", "https://gitlab.example.com/group/repo.git", "main", ""),
        ("https://gitlab.example.com/a/b/c/repo/-/tree/v1.2/envs/prod/?ref_type=tags", "https://gitlab.example.com/a/b/c/repo.git", "v1.2", "envs/prod"),
        ("https://gitlab.example.com:8443/g/repo/-/tree/feat%2Fx/dir", "https://gitlab.example.com:8443/g/repo.git", "feat/x", "dir"),
        ("https://gitlab.com/a/b/repo/-/tree/main/x", "https://gitlab.com/a/b/repo.git", "main", "x"),
        ("https://github.com/org/repo/tree/main/a/b", "https://github.com/org/repo.git", "main", "a/b"),
        ("https://git.example.com/group/repo", "https://git.example.com/group/repo", "", ""),
        ("https://git.example.com/group/sub/repo/", "https://git.example.com/group/sub/repo", "", ""),
        ("https://git.example.com/group/repo//envs/prod?ref=v1", "https://git.example.com/group/repo", "v1", "envs/prod"),
    ],
)
def test_self_hosted_git_urls(source: str, url: str, ref: str, subdir: str) -> None:
    p = parse_module_source(source)
    assert (p["kind"], p["url"], p["ref"], p["subdir"]) == ("git", url, ref, subdir)


def test_other_sources_keep_their_kind() -> None:
    assert parse_module_source("terraform-aws-modules/vpc/aws")["kind"] == "registry"
    assert parse_module_source("app.example.com/org/vpc/aws")["kind"] == "registry"
    assert parse_module_source("https://example.com/a/b/mod.zip")["kind"] == "archive"
    assert parse_module_source("https://example.com/vpc")["kind"] == "unknown"
    assert parse_module_source("./x")["kind"] == "local"


def test_browser_urls_still_pass_the_ref_and_url_checks(tmp_path: Path) -> None:
    for bad in ("https://gitlab.example.com/g/r/-/tree/--upload-pack=x", "https://gitlab.example.com/g/r/-/tree/a%20b", "https://h/g/r/-/tree/a..b"):
        with pytest.raises(ValueError, match="unsafe git ref"):
            resolve_root_dir(bad, cache_dir=tmp_path)


def test_credentials_are_dropped_from_clone_cache_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def _fake_git(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[0] == "clone":
            (Path(args[-1]) / ".git").mkdir(parents=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(remote, "_git", _fake_git)
    first = resolve_root_dir("https://u:hunter2@git.example.com/g/r", cache_dir=tmp_path)
    assert calls[-1][-3:] == ["set-url", "origin", "https://git.example.com/g/r"]
    assert resolve_root_dir(clean_source("https://u:hunter2@git.example.com/g/r"), cache_dir=tmp_path) == first
    assert sum(c[0] == "clone" for c in calls) == 1

    def _failing_git(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(128, args, "", "fatal: could not read https://u:hunter2@git.example.com/g/x")

    monkeypatch.setattr(remote, "_git", _failing_git)
    with pytest.raises(ValueError) as err:
        resolve_root_dir("https://u:hunter2@git.example.com/g/x", cache_dir=tmp_path)
    assert "hunter2" not in str(err.value) and "git failed" in str(err.value)
