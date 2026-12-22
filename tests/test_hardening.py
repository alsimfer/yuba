"""Regression tests for the review pass: output escaping, secrets, moved prefixes, server and fetch safety."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from yuba import remote
from yuba.diff import diff_git_refs, diff_paths
from yuba.evaluator import Evaluator
from yuba.remote import resolve_module_source, resolve_root_dir, select_version
from yuba.render import BUNDLE_PATH, _safe_json_for_script, render_html
from yuba.schema import build_graph_payload
from yuba.semantic import (
    analyze_semantics,
    load_user_layout,
    load_user_links,
    resolve_moved_address,
    save_user_layout,
    save_user_links,
)
from yuba.server import YubaServerState, make_handler

HOSTILE = '</script><script>alert(1)</script><!--   & >'


def _write(root: Path, text: str, name: str = "main.tf") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text, encoding="utf-8")


def test_embedded_json_cannot_break_out_of_script() -> None:
    js = _safe_json_for_script({"comment": HOSTILE, HOSTILE: [HOSTILE]})
    for raw in ("<", ">", "&", " "):
        assert raw not in js
    assert json.loads(js) == {"comment": HOSTILE, HOSTILE: [HOSTILE]}


@pytest.mark.skipif(not BUNDLE_PATH.is_file(), reason="frontend bundle not built")
def test_rendered_html_keeps_hostile_values_inside_the_data_script(tmp_path: Path) -> None:
    _write(tmp_path, f'# {HOSTILE}\nresource "aws_s3_bucket" "b" {{\n  bucket = "{HOSTILE.replace(chr(0x2028), "")}"\n}}\n')
    payload = build_graph_payload(Evaluator(tmp_path).evaluate())
    html = render_html(payload, mode="server")
    assert html.count("</script>") == BUNDLE_PATH.read_text(encoding="utf-8").count("</script>")
    assert "alert(1)" in html  # present, but only as escaped JSON text
    assert 'window.__YUBA_MODE__ = "server"' in html
    with pytest.raises(ValueError):
        render_html(payload, mode='"x"')


def test_sensitive_tag_maps_and_for_each_keys_never_reach_the_payload(tmp_path: Path) -> None:
    _write(
        tmp_path,
        """
variable "tags" {
  type      = map(string)
  sensitive = true
  default   = { Name = "hunter2-name", Owner = "hunter2-owner" }
}
variable "names" {
  type      = set(string)
  sensitive = true
  default   = ["hunter2-a"]
}
variable "rules" {
  type      = map(number)
  sensitive = true
  default   = { hunter2-rule = 8443 }
}
resource "aws_s3_bucket" "tagged" {
  bucket = "plain"
  tags   = var.tags
}
resource "aws_s3_bucket" "each" {
  for_each = var.names
  bucket   = each.value
}
module "m" {
  source   = "./m"
  for_each = var.names
}
resource "aws_security_group" "sg" {
  dynamic "ingress" {
    for_each = var.rules
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      description = ingress.key
    }
  }
}
""",
    )
    _write(tmp_path / "m", 'resource "aws_sqs_queue" "q" {}\n')
    payload = build_graph_payload(Evaluator(tmp_path).evaluate())
    text = json.dumps(payload)
    assert "hunter2" not in text
    tagged = next(n for n in payload["nodes"] if n["id"] == "aws_s3_bucket.tagged")
    assert tagged["tags"] == {} and tagged["label"] == "tagged"
    assert any("for_each uses a sensitive value" in d["message"] for d in payload["diagnostics"])


def test_moved_follows_module_and_whole_resource_moves() -> None:
    moved = [
        {"from": "module.old", "to": "module.new"},
        {"from": "aws_instance.a", "to": "aws_instance.b"},
        {"from": "aws_instance.b", "to": "aws_instance.c"},
        {"from": "module.loop1", "to": "module.loop2"},
        {"from": "module.loop2", "to": "module.loop1"},
    ]
    assert resolve_moved_address("module.old.aws_sqs_queue.q", moved) == "module.new.aws_sqs_queue.q"
    assert resolve_moved_address('module.old["x"].aws_sqs_queue.q', moved) == 'module.new["x"].aws_sqs_queue.q'
    assert resolve_moved_address("module.older.aws_sqs_queue.q", moved) == "module.older.aws_sqs_queue.q"
    assert resolve_moved_address('aws_instance.a["k"]', moved) == 'aws_instance.c["k"]'
    assert resolve_moved_address("module.loop1.x.y", moved) in ("module.loop1.x.y", "module.loop2.x.y")


def test_module_move_rewrites_links_layout_and_diff(tmp_path: Path) -> None:
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    _write(v1 / "mod", 'resource "aws_sqs_queue" "q" { name = "q" }\n')
    _write(v2 / "mod", 'resource "aws_sqs_queue" "q" { name = "q" }\n')
    _write(v1, 'module "old" { source = "./mod" }\nresource "aws_sns_topic" "t" {}\n')
    _write(v2, 'module "new" { source = "./mod" }\nresource "aws_sns_topic" "t" {}\nmoved {\n  from = module.old\n  to   = module.new\n}\n')
    save_user_links(v2, [{"id": "user:1", "source": "aws_sns_topic.t", "target": "module.old.aws_sqs_queue.q"}])
    save_user_layout(v2, {"constraints": {"mod:module.old": {"slot": "top"}, "aws_sns_topic.t": {"leftOf": "module.old.aws_sqs_queue.q"}}})

    ev = Evaluator(v2).evaluate()
    sem = analyze_semantics(ev)
    assert not sem.link_conflicts
    assert any(e["target"] == "module.new.aws_sqs_queue.q" for e in sem.edges)
    layout = load_user_layout(v2, ev.moved)
    assert layout["constraints"]["mod:module.new"] == {"slot": "top"}
    assert layout["constraints"]["aws_sns_topic.t"]["leftOf"] == "module.new.aws_sqs_queue.q"

    counts = diff_paths(v1, v2)["diffSummary"]["counts"]
    assert counts["moved"] == 1 and counts["added"] == 0 and counts["removed"] == 0


def test_user_files_are_validated_and_bad_entries_do_not_discard_the_rest(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_user_links(tmp_path, [{"source": "a"}])
    with pytest.raises(ValueError):
        save_user_layout(tmp_path, {"constraints": {"a": {"slot": "sideways"}}})
    assert not (tmp_path / "yuba.layout.json").exists()

    (tmp_path / "yuba.layout.json").write_text(
        json.dumps({"constraints": {"a": {"slot": "top"}, "b": "nonsense", "c": {"slot": "x", "leftOf": "a"}}, "pins": []}),
        encoding="utf-8",
    )
    assert load_user_layout(tmp_path)["constraints"] == {"a": {"slot": "top"}, "c": {"leftOf": "a"}}
    (tmp_path / "yuba.links.json").write_text(json.dumps({"links": ["junk", {"source": "a", "target": "b", "label": 3}]}), encoding="utf-8")
    assert load_user_links(tmp_path) == [{"source": "a", "target": "b"}]
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_malformed_user_rules_and_all_protocol_labels(tmp_path: Path) -> None:
    _write(
        tmp_path,
        """
resource "aws_security_group" "sg" {
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
""",
    )
    (tmp_path / "yuba.rules.json").write_text(
        json.dumps({"rules": ["junk", {"id": "r", "attrs": "name"}], "categories": {"X": "aws_sqs_queue"}}), encoding="utf-8"
    )
    sem = analyze_semantics(Evaluator(tmp_path).evaluate())
    assert any(e["label"] == "out all" for e in sem.edges)


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    _write(tmp_path, 'resource "aws_vpc" "a" {}\nresource "aws_vpc" "b" {}\n')
    state = YubaServerState(tmp_path)
    state.evaluate()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1], tmp_path
    finally:
        srv.shutdown()
        srv.server_close()


def _post(port: int, path: str, body: bytes, headers: dict[str, str]) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def test_server_refuses_cross_site_rebinding_and_bad_bodies(server: tuple[int, Path]) -> None:
    port, root = server
    good = json.dumps({"constraints": {"aws_vpc.a": {"slot": "top"}}}).encode()
    js = {"Content-Type": "application/json"}
    assert _post(port, "/api/layout", good, {**js, "Origin": "https://evil.example"}) == 403
    assert _post(port, "/api/layout", good, {**js, "Sec-Fetch-Site": "cross-site"}) == 403
    assert _post(port, "/api/layout", good, {"Content-Type": "text/plain"}) == 415
    assert _post(port, "/api/layout", good, {**js, "Host": "evil.example:80"}) == 403
    assert _post(port, "/api/layout", b"{not json", js) == 400
    assert _post(port, "/api/layout", b'{"constraints": {"a": {"slot": 7}}}', js) == 400
    assert _post(port, "/api/links", b'{"links": [{"source": 1}]}', js) == 400
    assert _post(port, "/api/layout", good, {**js, "Content-Length": str(64 * 1024 * 1024)}) == 413
    assert not (root / "yuba.layout.json").exists()
    assert not (root / "yuba.links.json").exists()

    assert _post(port, "/api/layout", good, {**js, "Origin": f"http://127.0.0.1:{port}"}) == 200
    assert json.loads((root / "yuba.layout.json").read_text())["constraints"] == {"aws_vpc.a": {"slot": "top"}}

    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/graph", headers={"Host": "attacker.example"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 403


def test_git_fetch_refuses_option_and_helper_injection(tmp_path: Path) -> None:
    for url in ("ext::sh -c touch% /tmp/pwned", "--upload-pack=touch /tmp/pwned", "-oProxyCommand=x", "fd::3"):
        with pytest.raises(ValueError):
            remote._validate_git_url(url)
    for ref in ("--output=/tmp/x", "-b", "a..b", "x y"):
        with pytest.raises(ValueError):
            remote._validate_ref(ref)
    res = resolve_module_source("git::ext::sh -c id", caller_dir=tmp_path, root_dir=tmp_path, fetch=True, cache_dir=tmp_path / "c")
    assert res.is_placeholder and ("unsafe" in res.error or "unsupported" in res.error)
    with pytest.raises(ValueError):
        diff_git_refs(tmp_path, "--output=/tmp/x", "HEAD")


def test_terraform_modules_manifest_cannot_point_outside(tmp_path: Path) -> None:
    secret = tmp_path / "outside"
    _write(secret, 'resource "aws_sqs_queue" "leak" {}\n')
    root = tmp_path / "root"
    _write(root, 'module "m" {\n  source = "acme/m/aws"\n}\n')
    (root / ".terraform" / "modules").mkdir(parents=True)
    (root / ".terraform" / "modules" / "modules.json").write_text(
        json.dumps({"Modules": [{"Key": "m", "Source": "acme/m/aws", "Dir": "../outside"}]}), encoding="utf-8"
    )
    ev = Evaluator(root).evaluate()
    assert not any("leak" in a for a in ev.instances)


def test_registry_version_constraints() -> None:
    versions = ["4.9.0", "5.0.0", "5.1.2", "5.2.0-beta1", "5.9.1", "6.0.0", "v5.10.0"]
    assert select_version(versions, "~> 5.0") == "v5.10.0"
    assert select_version(versions, "~> 5.1.0") == "5.1.2"
    assert select_version(versions, ">= 5.0, < 5.9, != 5.1.2") == "5.0.0"
    assert select_version(versions, "5.2.0-beta1") == "5.2.0-beta1"
    assert select_version(versions, "~> 6") == "6.0.0"
    with pytest.raises(ValueError):
        select_version(versions, "> 7")


def _git(*args: str, cwd: Path) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def test_root_dir_from_git_url_and_module_reads_its_own_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _write(repo / "envs" / "prod", 'module "shared" {\n  source = "../../shared"\n}\n')
    _write(repo / "shared", 'resource "aws_sqs_queue" "q" {\n  name = trimspace(file("${path.module}/name.txt"))\n}\n')
    (repo / "shared" / "name.txt").write_text("from-file\n", encoding="utf-8")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", ".", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    _git("tag", "v1", cwd=repo)

    cache = tmp_path / "cache"
    monkeypatch.setattr(remote, "CACHE_DIR", cache)
    root = resolve_root_dir(f"git::file://{repo}//envs/prod?ref=v1", cache_dir=cache)
    assert root.is_relative_to(cache) and root.name == "prod"
    ev = Evaluator(root).evaluate()
    q = ev.instances["module.shared.aws_sqs_queue.q"]
    assert q.attributes["name"].val == "from-file"
    assert not [p for p in (cache / "git").iterdir() if p.name.startswith(".")]

    with pytest.raises(ValueError):
        resolve_root_dir(str(tmp_path / "missing" / "dir" / "x"))


def test_archive_with_traversal_member_is_rejected_and_not_cached(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"pwned"
        info = tarfile.TarInfo("../escape.tf")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    archive = tmp_path / "mod.tar.gz"
    archive.write_bytes(buf.getvalue())
    cache = tmp_path / "cache"
    res = resolve_module_source(f"file://{archive}", caller_dir=tmp_path, root_dir=tmp_path, fetch=True, cache_dir=cache)
    assert res.is_placeholder and "unsafe" in res.error
    assert not (tmp_path / "escape.tf").exists()
    assert list((cache / "archive").iterdir()) == []
