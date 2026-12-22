"""Focused unit tests for Yuba's pure-Python HCL2 & JSON parser."""

from __future__ import annotations

from yuba.ast_nodes import ConditionalExpr, LiteralExpr
from yuba.hcl_parser import parse_expression, parse_hcl, parse_hcl_json


def test_chained_conditional_is_right_associative() -> None:
    expr = parse_expression('a ? "x" : b ? "y" : "z"')
    assert isinstance(expr, ConditionalExpr)
    assert isinstance(expr.false_expr, ConditionalExpr)


def test_scientific_notation_and_negative_exponent() -> None:
    expr = parse_expression("1e-3")
    assert isinstance(expr, LiteralExpr)
    assert expr.value == 0.001


def test_heredoc_trailing_spaces_on_closing_marker_and_escaped_interp() -> None:
    src = (
        'locals {\n'
        '  esc = "$${${var.x}}"\n'
        '  doc = <<-EOF\n'
        '    hello\n'
        '  EOF   \n'
        '}\n'
    )
    pf = parse_hcl(src, "test.tf")
    assert pf.diagnostics == []
    assert len(pf.blocks) == 1
    assert set(pf.blocks[0].attributes.keys()) == {"esc", "doc"}


def test_error_resilience_returns_diagnostic_instead_of_crashing() -> None:
    pf = parse_hcl('resource "aws_vpc" "bad" { cidr = [ }', "broken.tf")
    assert len(pf.diagnostics) == 1
    assert pf.diagnostics[0].severity == "error"
    assert pf.diagnostics[0].file == "broken.tf"


def test_json_hcl_parsing() -> None:
    pf = parse_hcl_json('{"resource": {"aws_vpc": {"main": {"cidr_block": "10.0.0.0/16"}}}}', "main.tf.json")
    assert pf.diagnostics == []
    assert len(pf.blocks) == 1
    assert pf.blocks[0].type == "resource"
    assert pf.blocks[0].labels == ["aws_vpc", "main"]
