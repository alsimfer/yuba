"""Typed AST nodes and diagnostics for Yuba's HCL2/OpenTofu parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SourceSpan:
    file: str
    line: int
    end_line: int


@dataclass(frozen=True)
class Diagnostic:
    severity: str  # "error" | "warning" | "info"
    message: str
    file: str
    line: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "message": self.message,
            "file": self.file,
            "line": self.line,
        }


class Expr:
    span: SourceSpan


@dataclass(frozen=True)
class LiteralExpr(Expr):
    value: Any
    span: SourceSpan


@dataclass(frozen=True)
class VarExpr(Expr):
    name: str
    span: SourceSpan


@dataclass(frozen=True)
class GetAttrExpr(Expr):
    base: Expr
    attr: str
    span: SourceSpan


@dataclass(frozen=True)
class IndexExpr(Expr):
    base: Expr
    index: Expr
    span: SourceSpan


@dataclass(frozen=True)
class SplatExpr(Expr):
    base: Expr
    full: bool  # True for [*], False for .*
    span: SourceSpan


@dataclass(frozen=True)
class UnaryExpr(Expr):
    op: str
    operand: Expr
    span: SourceSpan


@dataclass(frozen=True)
class BinaryExpr(Expr):
    op: str
    left: Expr
    right: Expr
    span: SourceSpan


@dataclass(frozen=True)
class ConditionalExpr(Expr):
    cond: Expr
    true_expr: Expr
    false_expr: Expr
    span: SourceSpan


@dataclass(frozen=True)
class CallExpr(Expr):
    name: str
    args: tuple[Expr, ...]
    expand_final: bool
    span: SourceSpan


@dataclass(frozen=True)
class TupleExpr(Expr):
    items: tuple[Expr, ...]
    span: SourceSpan


@dataclass(frozen=True)
class ObjectItem:
    key: Expr
    value: Expr
    raw_ident_key: str | None = None


@dataclass(frozen=True)
class ObjectExpr(Expr):
    items: tuple[ObjectItem, ...]
    span: SourceSpan


@dataclass(frozen=True)
class ForExpr(Expr):
    key_var: str | None
    val_var: str
    coll: Expr
    key_expr: Expr | None
    val_expr: Expr
    cond_expr: Expr | None
    is_object: bool
    group: bool
    span: SourceSpan


@dataclass(frozen=True)
class TemplateExpr(Expr):
    parts: tuple[Expr, ...]
    span: SourceSpan


@dataclass(frozen=True)
class TemplateIfExpr(Expr):
    cond: Expr
    true_parts: tuple[Expr, ...]
    false_parts: tuple[Expr, ...]
    span: SourceSpan


@dataclass(frozen=True)
class TemplateForExpr(Expr):
    key_var: str | None
    val_var: str
    coll: Expr
    body_parts: tuple[Expr, ...]
    span: SourceSpan


@dataclass
class Attr:
    name: str
    expr: Expr
    raw: str
    span: SourceSpan


@dataclass
class Block:
    type: str
    labels: list[str]
    attributes: dict[str, Attr] = field(default_factory=dict)
    blocks: list[Block] = field(default_factory=list)
    span: SourceSpan = field(default_factory=lambda: SourceSpan("", 1, 1))
    comment: str = ""


@dataclass
class ParsedFile:
    path: str
    attributes: dict[str, Attr] = field(default_factory=dict)
    blocks: list[Block] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
