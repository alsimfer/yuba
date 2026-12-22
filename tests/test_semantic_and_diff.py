"""Focused unit tests for semantic links, network view, moved tracking, diff, remote parser, and HTTP server."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from yuba.diff import diff_paths
from yuba.evaluator import Evaluator
from yuba.remote import parse_module_source
from yuba.schema import build_graph_payload
from yuba.semantic import (
    INTERNET_NODE_ID,
    analyze_semantics,
    load_user_layout,
    save_user_layout,
    save_user_links,
)
from yuba.server import YubaServerState, make_handler


def test_internet_node_traffic_and_literal_match(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
provider "aws" { region = "eu-west-1" }
resource "aws_vpc" "main" { cidr_block = "10.0.0.0/16" }
resource "aws_subnet" "pub" {
  vpc_id                  = aws_vpc.main.id
  cidr_block              = "10.0.1.0/24"
  map_public_ip_on_launch = true
}
resource "aws_security_group" "edge" {
  name   = "edge"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
resource "aws_s3_bucket" "logs" { bucket = "my-literal-logs" }
resource "aws_s3_bucket_versioning" "logs_v" { bucket = "my-literal-logs" }
""",
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    sem = analyze_semantics(ev)
    assert sem.has_internet is True
    assert any(e["source"] == INTERNET_NODE_ID and e["target"] == "aws_security_group.edge" and "tcp/443" in e["label"] for e in sem.edges)
    assert any(e["source"] == "aws_s3_bucket_versioning.logs_v" and e["target"] == "aws_s3_bucket.logs" for e in sem.edges)
    assert sem.network_groups["aws_subnet.pub"]["tier"] == "Public Subnets"
    assert sem.network_groups["aws_subnet.pub"]["region"] == "eu-west-1"


def test_moved_updates_custom_links_and_layout_and_detects_conflicts(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
resource "aws_sqs_queue" "q" { name = "q" }
resource "aws_lambda_function" "fn_v2" { function_name = "fn" }
moved {
  from = aws_lambda_function.fn_v1
  to   = aws_lambda_function.fn_v2
}
""",
        encoding="utf-8",
    )
    save_user_links(
        tmp_path,
        [
            {"id": "user:ok", "source": "aws_sqs_queue.q", "target": "aws_lambda_function.fn_v1", "kind": "custom", "label": "feeds"},
            {"id": "user:gone", "source": "aws_sqs_queue.q", "target": "aws_lambda_function.deleted", "kind": "custom", "label": "stale"},
        ],
    )
    save_user_layout(tmp_path, {"version": "1", "constraints": {"aws_lambda_function.fn_v1": {"slot": "top"}}, "pins": {}})

    ev = Evaluator(tmp_path).evaluate()
    sem = analyze_semantics(ev)
    assert len(sem.moved_link_updates) == 1
    assert any(e["target"] == "aws_lambda_function.fn_v2" and e["kind"] == "custom" for e in sem.edges)
    assert len(sem.link_conflicts) == 1
    assert sem.link_conflicts[0]["missing"] == ["aws_lambda_function.deleted"]

    layout = load_user_layout(tmp_path, ev.moved)
    assert "aws_lambda_function.fn_v2" in layout["constraints"]


def test_diff_detects_added_removed_changed_moved(tmp_path: Path) -> None:
    d1 = tmp_path / "v1"
    d2 = tmp_path / "v2"
    d1.mkdir()
    d2.mkdir()
    (d1 / "main.tf").write_text(
        'resource "aws_vpc" "main" { cidr_block = "10.0.0.0/16" }\n'
        'resource "aws_subnet" "old" { vpc_id = aws_vpc.main.id cidr_block = "10.0.1.0/24" }\n'
        'resource "aws_s3_bucket" "drop" { bucket = "drop" }\n',
        encoding="utf-8",
    )
    (d2 / "main.tf").write_text(
        'resource "aws_vpc" "main" { cidr_block = "10.1.0.0/16" }\n'
        'resource "aws_subnet" "new" { vpc_id = aws_vpc.main.id cidr_block = "10.0.1.0/24" }\n'
        'resource "aws_s3_bucket" "add" { bucket = "add" }\n'
        'moved { from = aws_subnet.old to = aws_subnet.new }\n',
        encoding="utf-8",
    )
    diff = diff_paths(d1, d2)
    counts = diff["diffSummary"]["counts"]
    assert counts == {"added": 1, "removed": 1, "changed": 1, "moved": 1, "unchanged": 0}


def test_remote_source_parser_variants() -> None:
    b = parse_module_source("https://github.com/org/repo/tree/main/modules/vpc")
    assert b == {"kind": "git", "url": "https://github.com/org/repo.git", "subdir": "modules/vpc", "ref": "main"}

    g = parse_module_source("git@github.com:org/repo.git//sub/dir?ref=v2.1.0")
    assert g == {"kind": "git", "url": "git@github.com:org/repo.git", "subdir": "sub/dir", "ref": "v2.1.0"}

    r = parse_module_source("terraform-aws-modules/vpc/aws//modules/vpc")
    assert r["kind"] == "registry" and r["namespace"] == "terraform-aws-modules" and r["subdir"] == "modules/vpc"


def test_server_persists_layout_and_links(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'resource "aws_vpc" "a" { cidr_block = "10.0.0.0/16" }\n'
        'resource "aws_vpc" "b" { cidr_block = "10.1.0.0/16" }\n',
        encoding="utf-8",
    )
    state = YubaServerState(tmp_path)
    state.evaluate()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # POST /api/layout
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/layout",
            data=json.dumps({"version": "1", "constraints": {"aws_vpc.a": {"slot": "top"}}, "pins": {}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        assert (tmp_path / "yuba.layout.json").is_file()

        # POST /api/links
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/links",
            data=json.dumps({"links": [{"id": "user:1", "source": "aws_vpc.a", "target": "aws_vpc.b", "kind": "custom", "label": "peered"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as resp2:
            body = json.loads(resp2.read().decode())
            assert body["ok"] is True
            assert len(body["userLinks"]) == 1
        assert (tmp_path / "yuba.links.json").is_file()

        # Validate schema payload still clean
        ev = Evaluator(tmp_path).evaluate()
        build_graph_payload(ev, validate=True)
    finally:
        srv.shutdown()
        srv.server_close()


def test_prefix_categories_and_remote_vpc_inference(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
provider "aws" {
  region = "eu-central-1"
}

module "vpc" {
  source = "terraform-aws-modules/vpc/aws"
}

resource "aws_ecr_repository" "app" {
  name = "app"
}

data "aws_iam_policy_document" "doc" {}

resource "aws_security_group" "app" {
  name   = "app"
  vpc_id = module.vpc.vpc_id
}

resource "aws_db_subnet_group" "db" {
  name       = "db"
  subnet_ids = module.vpc.database_subnets
}

resource "aws_db_instance" "pg" {
  identifier           = "pg"
  db_subnet_group_name = aws_db_subnet_group.db.name
  vpc_security_group_ids = [aws_security_group.app.id]
}
""",
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    sem = analyze_semantics(ev)

    assert sem.categories["aws_ecr_repository.app"] == "Storage"
    assert sem.categories["data.aws_iam_policy_document.doc"] == "Identity & IAM"
    assert sem.network_groups["data.aws_iam_policy_document.doc"]["region"] == "global"
    assert sem.network_groups["aws_security_group.app"]["vpc"] == "module.vpc"
    assert sem.network_groups["aws_security_group.app"]["vpcLabel"] == "module.vpc (remote)"
    assert sem.network_groups["aws_db_instance.pg"]["vpc"] == "module.vpc"
    assert sem.network_groups["aws_db_instance.pg"]["tier"] == "Data Subnets"

