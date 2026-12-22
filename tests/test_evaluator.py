"""Focused unit tests for Yuba's static HCL evaluator."""

from __future__ import annotations

import json
from pathlib import Path

from yuba.evaluator import Evaluator
from yuba.schema import build_graph_payload


def test_nested_dynamic_blocks_and_value_flow(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
locals {
  rules = {
    http  = { port = 80, cidrs = ["0.0.0.0/0"] }
    https = { port = 443, cidrs = ["0.0.0.0/0"] }
  }
}
resource "aws_vpc" "main" {
  cidr_block = "10.0.0.0/16"
}
resource "aws_security_group" "web" {
  name   = "web"
  vpc_id = aws_vpc.main.id
  dynamic "ingress" {
    for_each = local.rules
    content {
      from_port   = ingress.value.port
      to_port     = ingress.value.port
      protocol    = "tcp"
      cidr_blocks = ingress.value.cidrs
    }
  }
}
""",
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    assert ev.diagnostics == []
    sg = ev.instances["aws_security_group.web"]
    assert len(sg.nested_blocks["ingress"]) == 2
    assert ("aws_vpc.main", "aws_security_group.web") in {(e["source"], e["target"]) for e in ev.value_flow_edges}


def test_sensitivity_scrubbing_and_values_supply_file(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
variable "secret_token" {
  type      = string
  sensitive = true
  default   = "DO-NOT-LEAK-TOKEN-999"
}
variable "env" {
  type = string
}
resource "aws_vpc" "main" {
  cidr_block = "10.0.0.0/16"
  tags       = { Env = var.env }
}
resource "aws_ssm_parameter" "tok" {
  name  = "/tok"
  value = var.secret_token
}
output "vpc_id" {
  value = aws_vpc.main.id
}
""",
        encoding="utf-8",
    )
    (tmp_path / "yuba.values.json").write_text(
        json.dumps({"variables": {"env": "prod"}, "attributes": {"aws_vpc.main.id": "vpc-123456"}}),
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    assert ev.root_outputs["vpc_id"].to_raw() == "vpc-123456"
    assert ev.instances["aws_vpc.main"].tags["Env"] == "prod"

    payload = build_graph_payload(ev, validate=True)
    dumped = json.dumps(payload)
    assert "DO-NOT-LEAK-TOKEN-999" not in dumped


def test_path_traversal_blocked_in_file_function(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        'resource "terraform_data" "bad" { input = file("../../../etc/passwd") }\n',
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    assert any("escapes workspace root" in d.message for d in ev.diagnostics)


def test_variable_downstream_reachability_tracks_taken_branch_only(tmp_path: Path) -> None:
    (tmp_path / "main.tf").write_text(
        """
variable "a" { default = "va" }
variable "b" { default = "vb" }
variable "pick_a" { default = true }
resource "terraform_data" "r" {
  input = var.pick_a ? var.a : var.b
}
""",
        encoding="utf-8",
    )
    ev = Evaluator(tmp_path).evaluate()
    r = ev.instances["terraform_data.r"]
    assert "a" in r.var_refs
    assert "pick_a" in r.var_refs
    assert "b" not in r.var_refs
