"""Checked-in diagrams (`--deterministic`, `--check`), CI runs, packaged assets and the tab icon."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import tomllib
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import pytest

import yuba
from yuba import cli, paths
from yuba.hub import HUB_PAGE, HubState, make_hub_handler
from yuba.recent import recent_path
from yuba.render import BUNDLE_PATH
from yuba.server import YubaServerState, make_handler

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "src" / "yuba" / "templates"
needs_bundle = pytest.mark.skipif(not BUNDLE_PATH.is_file(), reason="frontend bundle not built")

MAIN_TF = """
variable "region" { default = "eu-west-1" }
variable "owner" {}
module "shared" { source = "../shared" }
resource "aws_vpc" "a" { cidr_block = "10.0.0.0/16" }
resource "aws_vpc" "b" { cidr_block = "10.1.0.0/16" }
resource "aws_subnet" "s" {
  for_each = toset(["x", "y", "z"])
  vpc_id   = each.key == "x" ? aws_vpc.a.id : aws_vpc.b.id
}
resource "aws_security_group" "both" { vpc_id = "${aws_vpc.b.id}${aws_vpc.a.id}" }
resource "aws_instance" "i" {
  subnet_id              = aws_subnet.s["x"].id
  vpc_security_group_ids = [aws_security_group.both.id]
  tags = {
    Planned = plantimestamp()
    Cwd     = path.cwd
    Main    = abspath("main.tf")
    Home    = pathexpand("~/.ssh/id")
    Hash    = filesha256(abspath("main.tf"))
    Owner   = var.owner
  }
  user_data = file("missing.sh")
  depends_on = [aws_vpc.a, aws_vpc.b, module.shared]
}
"""


def _repo(base: Path) -> Path:
    """A root with a sibling module and a var file outside it; returns the root."""
    root = base / "repo" / "prod"
    root.mkdir(parents=True)
    (root / "main.tf").write_text(MAIN_TF, encoding="utf-8")
    (base / "repo" / "shared").mkdir()
    (base / "repo" / "shared" / "s.tf").write_text('resource "aws_sqs_queue" "q" { name = file("nope.txt") }\n', encoding="utf-8")
    (base / "repo" / "common.tfvars").write_text('owner = "team"\n', encoding="utf-8")
    return root


def _args(root: Path) -> list[str]:
    return [str(root), "--var-file", str(root.parent / "common.tfvars")]


# -- --deterministic -----------------------------------------------------------


@needs_bundle
def test_deterministic_output_is_identical_for_every_run_and_checkout(tmp_path: Path) -> None:
    results = set()
    for i, seed in enumerate(("0", "1", "2", "3")):
        root = _repo(tmp_path / f"checkout{i}")
        html, graph = tmp_path / f"{i}.html", tmp_path / f"{i}.json"
        subprocess.run(
            [sys.executable, "-m", "yuba", "diagram", *_args(root), "-o", str(html), "--json", str(graph), "--deterministic", "--validate"],
            check=True,
            capture_output=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        results.add((html.read_bytes(), graph.read_bytes()))
    assert len(results) == 1
    html_bytes, graph_bytes = results.pop()
    assert str(tmp_path).encode() not in html_bytes + graph_bytes
    assert str(Path.home()).encode() not in graph_bytes

    payload = json.loads(graph_bytes)
    assert "generatedAt" not in payload["meta"]
    nodes = {n["id"]: n for n in payload["nodes"]}
    tags = nodes["aws_instance.i"]["attributes"]["tags"]
    assert (tags["Cwd"], tags["Main"], tags["Home"]) == (".", "main.tf", "~/.ssh/id")
    assert re.fullmatch(r"[0-9a-f]{64}", tags["Hash"])
    assert nodes["module.shared.aws_sqs_queue.q"]["file"] == "../shared/s.tf"
    assert {d["file"] for d in payload["diagnostics"]} == {"main.tf", "../shared/s.tf"}
    root_module = next(m for m in payload["modules"] if m["path"] == "")
    assert {v["name"]: v["origin"] for v in root_module["variables"]}["owner"] == "../common.tfvars"


def test_eval_has_a_timestamp_only_without_deterministic(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path)
    assert cli.main(["eval", *_args(root), "--deterministic", "--validate"]) == 0
    first = capsys.readouterr().out
    assert cli.main(["eval", *_args(root), "--deterministic"]) == 0
    assert capsys.readouterr().out == first
    assert "generatedAt" not in json.loads(first)["meta"]
    assert cli.main(["eval", *_args(root)]) == 0
    assert "generatedAt" in json.loads(capsys.readouterr().out)["meta"]


# -- --check -------------------------------------------------------------------


@needs_bundle
def test_diagram_check_reports_drift_without_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path)
    out, graph = tmp_path / "docs" / "infra.html", tmp_path / "docs" / "infra.json"
    base = ["diagram", *_args(root), "-o", str(out)]
    assert cli.main([*base, "--check"]) == 1
    assert "is missing" in capsys.readouterr().err
    assert not out.parent.exists()

    assert cli.main([*base, "--deterministic", "--json", str(graph)]) == 0
    assert cli.main([*base, "--check"]) == 0
    assert cli.main([*base, "--check", "--json", str(graph)]) == 0
    graph.write_text("{}", encoding="utf-8")
    assert cli.main([*base, "--check", "--json", str(graph)]) == 1
    assert graph.read_text(encoding="utf-8") == "{}"

    before = out.read_bytes(), out.stat().st_mtime_ns
    (root / "more.tf").write_text('resource "aws_sns_topic" "t" {}\n', encoding="utf-8")
    capsys.readouterr()
    assert cli.main([*base, "--check"]) == 1
    assert "is out of date" in capsys.readouterr().err
    assert (out.read_bytes(), out.stat().st_mtime_ns) == before

    assert cli.main([*base]) == 0  # with a timestamp
    assert cli.main([*base, "--check"]) == 1


@needs_bundle
def test_diff_is_deterministic_and_checkable(tmp_path: Path) -> None:
    root = _repo(tmp_path / "v1")
    after = tmp_path / "v2" / "repo"
    shutil.copytree(root.parent, after)
    (after / "prod" / "more.tf").write_text('resource "aws_sns_topic" "t" {}\n', encoding="utf-8")
    out, graph = tmp_path / "diff.html", tmp_path / "diff.json"
    args = ["diff", str(root), str(after / "prod"), "-o", str(out)]
    assert cli.main([*args, "--check"]) == 1
    assert not out.exists()
    assert cli.main([*args, "--deterministic", "--json", str(graph)]) == 0
    first = out.read_bytes(), graph.read_bytes()
    assert cli.main([*args, "--deterministic", "--json", str(graph)]) == 0
    assert (out.read_bytes(), graph.read_bytes()) == first
    assert "generatedAt" not in json.loads(first[1])["meta"]
    assert cli.main([*args, "--check"]) == 0


# -- recent list ---------------------------------------------------------------


@needs_bundle
def test_recent_list_is_left_alone_in_ci_and_on_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    args = ["diagram", str(root), "-o", str(tmp_path / "o.html")]
    assert cli.main([*args, "--no-recent"]) == 0
    assert cli.main([*args, "--check"]) == 1
    for value in ("true", "1", "yes", "woodpecker"):
        monkeypatch.setenv("CI", value)
        assert cli.main(args) == 0
    assert not recent_path().exists()
    monkeypatch.setenv("CI", "false")
    assert cli.main(args) == 0
    assert recent_path().is_file()


# -- version and packaged files --------------------------------------------------


def test_version_option(capsys: pytest.CaptureFixture[str]) -> None:
    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert yuba.__version__ == version
    for flag in ("--version", "-V"):
        with pytest.raises(SystemExit) as exit_info:
            cli.main([flag])
        assert exit_info.value.code == 0
        assert capsys.readouterr().out == f"yuba {version}\n"


def test_package_dir_in_a_frozen_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert paths.package_dir() == REPO / "src" / "yuba"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert paths.package_dir() == tmp_path / "yuba"


# -- tab icon --------------------------------------------------------------------


def _icons(html: str) -> tuple[str, bytes]:
    links = re.findall(r'<link rel="icon"[^>]* href="data:([^,"]*),([^"]*)"', html)
    assert [mime for mime, _ in links] == ["image/svg+xml", "image/png;base64"]
    return unquote(links[0][1]), base64.b64decode(links[1][1])


@needs_bundle
def test_pages_embed_the_icon_files(tmp_path: Path) -> None:
    out = tmp_path / "o.html"
    assert cli.main(["diagram", str(_repo(tmp_path)), "-o", str(out)]) == 0
    expected = (TEMPLATES / "favicon.svg").read_text(encoding="utf-8").strip(), (TEMPLATES / "favicon.png").read_bytes()
    for page in (out, HUB_PAGE, REPO / "frontend" / "index.html"):
        assert _icons(page.read_text(encoding="utf-8")) == expected


@pytest.fixture(params=["server", "hub"])
def port(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[int]:
    handlers: dict[str, Callable[[], type[BaseHTTPRequestHandler]]] = {
        "server": lambda: make_handler(YubaServerState(tmp_path)),
        "hub": lambda: make_hub_handler(HubState()),
    }
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handlers[request.param]())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_servers_answer_favicon_requests(port: int) -> None:
    bodies = {}
    for name, ctype in (("ico", "image/x-icon"), ("png", "image/png"), ("svg", "image/svg+xml")):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", f"/favicon.{name}")
        resp = conn.getresponse()
        assert (resp.status, resp.getheader("Content-Type")) == (200, ctype)
        assert resp.headers.get_all("Cache-Control") == ["public, max-age=86400"]
        bodies[name] = resp.read()
        conn.close()
    assert bodies["png"].startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", bodies["png"][16:24]) == (32, 32)
    assert bodies["svg"].startswith(b"<svg ")
    size, offset = struct.unpack("<II", bodies["ico"][14:22])
    assert bodies["ico"][:6] == b"\0\0\1\0\1\0" and bodies["ico"][offset : offset + size] == bodies["png"]
