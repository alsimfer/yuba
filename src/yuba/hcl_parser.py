"""Pure-Python HCL2 / OpenTofu native and JSON parser with exact line tracking.

Handles the full OpenTofu HCL2 grammar including chained right-associative
conditionals, scientific notation, heredocs (with trailing spaces on closing
markers), escaped template interpolations ($${...}), template directives
(%{if}/%{for} with whitespace chomping ~), splats, for-expressions, dynamic
blocks, leading comments, and .tf.json / .tofu.json files.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yuba.ast_nodes import (
    Attr,
    BinaryExpr,
    Block,
    CallExpr,
    ConditionalExpr,
    Diagnostic,
    Expr,
    ForExpr,
    GetAttrExpr,
    IndexExpr,
    LiteralExpr,
    ObjectExpr,
    ObjectItem,
    ParsedFile,
    SourceSpan,
    SplatExpr,
    TemplateExpr,
    TemplateForExpr,
    TemplateIfExpr,
    TupleExpr,
    UnaryExpr,
    VarExpr,
)


class ParseError(Exception):
    def __init__(self, message: str, line: int) -> None:
        super().__init__(message)
        self.message = message
        self.line = line


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    line: int
    start: int
    end: int


_TWO_CHAR_OPS = {"==", "!=", "<=", ">=", "&&", "||", "=>", "::"}
_SINGLE_CHARS = set("{}[]().,:=+-*/%!?<>")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_NUMBER_RE = re.compile(
    r"(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)


def _strip_heredoc_indent(text: str) -> str:
    lines = text.splitlines(keepends=True)
    indents = [
        len(line) - len(line.lstrip(" \t"))
        for line in lines
        if line.strip(" \t\r\n")
    ]
    if not indents:
        return text
    min_indent = min(indents)
    return "".join(
        line[min_indent:] if len(line) >= min_indent and line[:min_indent].strip(" \t") == "" else line
        for line in lines
    )


def tokenize(src: str) -> tuple[list[Token], dict[int, str]]:
    """Lex HCL2 source into tokens and a map of line -> comment text."""
    tokens: list[Token] = []
    comments: dict[int, str] = {}
    n = len(src)
    i = 0
    line = 1

    while i < n:
        ch = src[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "\n":
            tokens.append(Token("NL", "\n", line, i, i + 1))
            line += 1
            i += 1
            continue
        # Line comments: # or //
        if ch == "#" or (ch == "/" and i + 1 < n and src[i + 1] == "/"):
            start = i
            j = src.find("\n", i)
            if j == -1:
                j = n
            text = src[start + (1 if ch == "#" else 2) : j].strip()
            comments[line] = text
            i = j
            continue
        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            start_line = line
            j = src.find("*/", i + 2)
            if j == -1:
                raise ParseError("Unterminated block comment", start_line)
            body = src[i + 2 : j]
            line += body.count("\n")
            comments[line] = body.strip()
            i = j + 2
            continue
        # Heredoc: <<EOF or <<-EOF
        if ch == "<" and i + 1 < n and src[i + 1] == "<":
            start = i
            start_line = line
            indented = False
            j = i + 2
            if j < n and src[j] == "-":
                indented = True
                j += 1
            m = _IDENT_RE.match(src, j)
            if m:
                marker = m.group(0)
                k = m.end()
                while k < n and src[k] in " \t\r":
                    k += 1
                if k < n and src[k] == "\n":
                    k += 1
                    line += 1
                    body_start = k
                    found_end = -1
                    while k < n:
                        line_end = src.find("\n", k)
                        if line_end == -1:
                            line_end = n
                        segment = src[k:line_end].rstrip("\r")
                        stripped = segment.strip(" \t") if indented else segment.rstrip(" \t")
                        if stripped == marker:
                            found_end = k
                            i = line_end + (1 if line_end < n else 0)
                            if line_end < n:
                                line += 1
                            break
                        k = line_end + (1 if line_end < n else 0)
                        if line_end < n:
                            line += 1
                    if found_end == -1:
                        raise ParseError(f"Unterminated heredoc <<{marker}", start_line)
                    raw_body = src[body_start:found_end]
                    tok_kind = "HEREDOC_INDENTED" if indented else "HEREDOC"
                    tokens.append(Token(tok_kind, raw_body, start_line, start, i))
                    tokens.append(Token("NL", "\n", line - 1, i, i))
                    continue
        # Quoted string (may contain ${...} or %{...} with nested braces/quotes)
        if ch == '"':
            start = i
            start_line = line
            i += 1
            buf: list[str] = []
            while i < n:
                c = src[i]
                if c == "\\":
                    if i + 1 < n:
                        buf.append(c)
                        buf.append(src[i + 1])
                        if src[i + 1] == "\n":
                            line += 1
                        i += 2
                        continue
                if c == "\n":
                    raise ParseError("Unterminated string literal", start_line)
                if c == '"':
                    i += 1
                    break
                # Escaped interpolation $${ or %%{
                if c in "$%" and i + 2 < n and src[i + 1] == c and src[i + 2] == "{":
                    buf.append(src[i : i + 3])
                    i += 3
                    continue
                # Template interpolation ${...} or directive %{...}
                if c in "$%" and i + 1 < n and src[i + 1] == "{":
                    buf.append(c)
                    buf.append("{")
                    i += 2
                    depth = 1
                    while i < n and depth > 0:
                        ic = src[i]
                        if ic == "\n":
                            line += 1
                            buf.append(ic)
                            i += 1
                        elif ic == '"':
                            # Nested quoted string inside ${...}
                            buf.append(ic)
                            i += 1
                            while i < n:
                                sc = src[i]
                                buf.append(sc)
                                if sc == "\\" and i + 1 < n:
                                    i += 1
                                    buf.append(src[i])
                                    i += 1
                                    continue
                                if sc == "\n":
                                    line += 1
                                i += 1
                                if sc == '"':
                                    break
                        elif ic == "{":
                            depth += 1
                            buf.append(ic)
                            i += 1
                        elif ic == "}":
                            depth -= 1
                            buf.append(ic)
                            i += 1
                        else:
                            buf.append(ic)
                            i += 1
                    continue
                buf.append(c)
                i += 1
            else:
                raise ParseError("Unterminated string literal", start_line)
            tokens.append(Token("STRING", "".join(buf), start_line, start, i))
            continue
        # Ellipsis ...
        if src[i : i + 3] == "...":
            tokens.append(Token("ELLIPSIS", "...", line, i, i + 3))
            i += 3
            continue
        # Two-character operators
        two = src[i : i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(Token(two, two, line, i, i + 2))
            i += 2
            continue
        # Numbers
        if ch.isdigit():
            m = _NUMBER_RE.match(src, i)
            if m:
                tokens.append(Token("NUMBER", m.group(0), line, i, m.end()))
                i = m.end()
                continue
        # Identifiers
        if ch.isalpha() or ch == "_":
            m = _IDENT_RE.match(src, i)
            if m:
                tokens.append(Token("IDENT", m.group(0), line, i, m.end()))
                i = m.end()
                continue
        # Single-char tokens
        if ch in _SINGLE_CHARS:
            tokens.append(Token(ch, ch, line, i, i + 1))
            i += 1
            continue
        raise ParseError(f"Unexpected character {ch!r}", line)

    tokens.append(Token("EOF", "", line, n, n))
    return tokens, comments


def _unescape_hcl_literal(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "r":
                out.append("\r")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt == '"':
                out.append('"')
                i += 2
            elif nxt == "\\":
                out.append("\\")
                i += 2
            elif nxt == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(raw[i + 2 : i + 6], 16)))
                    i += 6
                except ValueError:
                    out.append(nxt)
                    i += 2
            elif nxt == "U" and i + 10 <= n:
                try:
                    out.append(chr(int(raw[i + 2 : i + 10], 16)))
                    i += 10
                except ValueError:
                    out.append(nxt)
                    i += 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_template_raw(raw: str, is_heredoc: bool) -> list[tuple[str, str]]:
    """Split a template string into ('lit'|'interp'|'dir', content) segments."""
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    n = len(raw)

    def flush_lit() -> None:
        if buf:
            text = "".join(buf)
            segments.append(("lit", text if is_heredoc else _unescape_hcl_literal(text)))
            buf.clear()

    while i < n:
        ch = raw[i]
        if not is_heredoc and ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(raw[i + 1])
            i += 2
            continue
        if ch in "$%" and i + 2 < n and raw[i + 1] == ch and raw[i + 2] == "{":
            # Escaped $${ or %%{ -> single ${ or %{
            buf.append(ch)
            buf.append("{")
            i += 3
            continue
        if ch in "$%" and i + 1 < n and raw[i + 1] == "{":
            flush_lit()
            kind = "interp" if ch == "$" else "dir"
            i += 2
            start = i
            depth = 1
            while i < n and depth > 0:
                c = raw[i]
                if c == '"':
                    i += 1
                    while i < n:
                        if raw[i] == "\\" and i + 1 < n:
                            i += 2
                            continue
                        if raw[i] == '"':
                            i += 1
                            break
                        i += 1
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            segments.append((kind, raw[start:i]))
            if i < n and raw[i] == "}":
                i += 1
            continue
        buf.append(ch)
        i += 1
    flush_lit()
    return segments


def _apply_template_chomp(
    segments: list[tuple[str, str]], *, is_heredoc: bool = False
) -> list[tuple[str, str]]:
    """Handle {~ and ~} whitespace chomping markers in template segments."""
    result = list(segments)
    for idx, (kind, content) in enumerate(result):
        if kind not in ("interp", "dir"):
            continue
        chomp_left = content.startswith("~")
        chomp_right = content.endswith("~")
        if chomp_left:
            content = content[1:]
        if chomp_right:
            content = content[:-1]
        result[idx] = (kind, content.strip())
        if chomp_left and idx > 0 and result[idx - 1][0] == "lit":
            if is_heredoc:
                result[idx - 1] = ("lit", re.sub(r"(?:\r?\n)?[ \t]*$", "", result[idx - 1][1]))
            else:
                result[idx - 1] = ("lit", result[idx - 1][1].rstrip(" \t\r\n"))
        if chomp_right and idx + 1 < len(result) and result[idx + 1][0] == "lit":
            if is_heredoc:
                result[idx + 1] = ("lit", re.sub(r"^[ \t]*\r?\n", "", result[idx + 1][1]))
            else:
                result[idx + 1] = ("lit", result[idx + 1][1].lstrip(" \t\r\n"))
    return result


def _dedent_heredoc_segments(segments: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Apply HCL2 <<- flushHeredoc dedenting only at line starts (seg 0 or right after '\\n')."""
    # Pass 1: find min leading spaces on lines starting at seg 0 or after '\n' that have content
    min_indent: int | None = None
    for idx, (kind, text) in enumerate(segments):
        if kind != "lit" or not text:
            continue
        lines = text.split("\n")
        start_li = 0 if idx == 0 else 1
        for li in range(start_li, len(lines)):
            ln = lines[li]
            # Only consider non-empty lines (or line prefixes before a directive/interp on the same line)
            is_last_piece = li == len(lines) - 1
            if ln.strip(" \t\r") == "" and not (is_last_piece and idx + 1 < len(segments)):
                continue
            indent = len(ln) - len(ln.lstrip(" "))
            if min_indent is None or indent < min_indent:
                min_indent = indent

    if not min_indent:
        return segments

    # Pass 2: strip min_indent spaces only at line starts (seg 0 line 0, or after '\n')
    out: list[tuple[str, str]] = []
    for idx, (kind, text) in enumerate(segments):
        if kind != "lit" or not text:
            out.append((kind, text))
            continue
        lines = text.split("\n")
        start_li = 0 if idx == 0 else 1
        for li in range(start_li, len(lines)):
            ln = lines[li]
            # Strip up to min_indent leading spaces
            strip_n = 0
            while strip_n < min_indent and strip_n < len(ln) and ln[strip_n] == " ":
                strip_n += 1
            lines[li] = ln[strip_n:]
        out.append((kind, "\n".join(lines)))
    return out


def parse_template(
    raw: str,
    file_path: str,
    line: int,
    is_heredoc: bool = False,
    indented_heredoc: bool = False,
) -> Expr:
    span = SourceSpan(file_path, line, line)
    if "${" not in raw and "%{" not in raw:
        val = _strip_heredoc_indent(raw) if indented_heredoc else (raw if is_heredoc else _unescape_hcl_literal(raw))
        return LiteralExpr(val, span)

    raw_segments = _apply_template_chomp(_split_template_raw(raw, is_heredoc), is_heredoc=is_heredoc)
    if indented_heredoc:
        raw_segments = _dedent_heredoc_segments(raw_segments)
    if not raw_segments:
        return LiteralExpr("", span)
    if len(raw_segments) == 1 and raw_segments[0][0] == "lit":
        return LiteralExpr(raw_segments[0][1], span)
    # Single-interpolation unwrap: "${expr}" evaluates directly to expr (preserving type!)
    if len(raw_segments) == 1 and raw_segments[0][0] == "interp":
        return parse_expression(raw_segments[0][1], file_path, line)

    idx = 0

    def parse_parts(stop_keywords: set[str]) -> tuple[list[Expr], str | None]:
        nonlocal idx
        parts: list[Expr] = []
        while idx < len(raw_segments):
            kind, content = raw_segments[idx]
            idx += 1
            if kind == "lit":
                if content:
                    parts.append(LiteralExpr(content, span))
            elif kind == "interp":
                parts.append(parse_expression(content, file_path, line))
            elif kind == "dir":
                stripped = content.strip()
                first_word = stripped.split(None, 1)[0] if stripped else ""
                if first_word in stop_keywords:
                    return parts, first_word
                if first_word == "if":
                    cond_src = stripped[2:].strip()
                    cond = parse_expression(cond_src, file_path, line)
                    true_parts, stopper = parse_parts({"else", "endif"})
                    false_parts: list[Expr] = []
                    if stopper == "else":
                        false_parts, _ = parse_parts({"endif"})
                    parts.append(
                        TemplateIfExpr(cond, tuple(true_parts), tuple(false_parts), span)
                    )
                elif first_word == "for":
                    header = stripped[3:].strip()
                    # "k, v in expr" or "v in expr"
                    m = re.match(
                        r"^([A-Za-z_][A-Za-z0-9_-]*)(?:\s*,\s*([A-Za-z_][A-Za-z0-9_-]*))?\s+in\s+(.+)$",
                        header,
                        re.DOTALL,
                    )
                    if not m:
                        raise ParseError(f"Invalid template for directive: {stripped}", line)
                    if m.group(2):
                        key_var: str | None = m.group(1)
                        val_var = m.group(2)
                    else:
                        key_var = None
                        val_var = m.group(1)
                    coll = parse_expression(m.group(3), file_path, line)
                    body_parts, _ = parse_parts({"endfor"})
                    parts.append(TemplateForExpr(key_var, val_var, coll, tuple(body_parts), span))
                else:
                    raise ParseError(f"Unknown template directive: {stripped}", line)
        return parts, None

    parts, _ = parse_parts(set())
    if len(parts) == 1 and isinstance(parts[0], LiteralExpr):
        return parts[0]
    return TemplateExpr(tuple(parts), span)


class _Parser:
    def __init__(self, src: str, file_path: str) -> None:
        self.src = src
        self.file_path = file_path
        self.tokens, self.comments = tokenize(src)
        self.pos = 0

    def peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        if self.pos < len(self.tokens) - 1:
            self.pos += 1
        return tok

    def skip_nl(self) -> None:
        while self.peek().kind == "NL":
            self.advance()

    def expect(self, kind: str) -> Token:
        tok = self.peek()
        if tok.kind != kind:
            raise ParseError(f"Expected {kind!r}, got {tok.kind!r}", tok.line)
        return self.advance()

    def leading_comment(self, line: int) -> str:
        lines: list[str] = []
        cur = line - 1
        while cur >= 1 and cur in self.comments:
            lines.append(self.comments[cur])
            cur -= 1
        lines.reverse()
        return "\n".join(ln for ln in lines if ln).strip()

    def parse_body(self, end_kind: str = "EOF") -> tuple[dict[str, Attr], list[Block]]:
        attrs: dict[str, Attr] = {}
        blocks: list[Block] = []
        while True:
            self.skip_nl()
            tok = self.peek()
            if tok.kind == end_kind or tok.kind == "EOF":
                break
            if tok.kind == "IDENT":
                nxt = self.peek(1)
                if nxt.kind == "=":
                    attr = self.parse_attribute()
                    attrs[attr.name] = attr
                else:
                    blocks.append(self.parse_block())
            elif tok.kind == "STRING" and self.peek(1).kind == "=":
                attr = self.parse_attribute()
                attrs[attr.name] = attr
            else:
                raise ParseError(
                    f"Unexpected token {tok.kind!r} in body", tok.line
                )
            # Consume optional newline or comma separator
            while self.peek().kind in ("NL", ","):
                self.advance()
        return attrs, blocks

    def parse_attribute(self) -> Attr:
        name_tok = self.advance()
        name = (
            _unescape_hcl_literal(name_tok.value)
            if name_tok.kind == "STRING"
            else name_tok.value
        )
        self.expect("=")
        expr_start = self.peek().start
        expr = self.parse_expr()
        expr_end = self.tokens[max(0, self.pos - 1)].end
        raw = self.src[expr_start:expr_end].strip()
        return Attr(
            name=name,
            expr=expr,
            raw=raw,
            span=SourceSpan(self.file_path, name_tok.line, expr.span.end_line),
        )

    def parse_block(self) -> Block:
        type_tok = self.expect("IDENT")
        comment = self.leading_comment(type_tok.line)
        labels: list[str] = []
        while self.peek().kind in ("STRING", "IDENT"):
            ltok = self.advance()
            labels.append(
                _unescape_hcl_literal(ltok.value) if ltok.kind == "STRING" else ltok.value
            )
        self.expect("{")
        attrs, blocks = self.parse_body("}")
        end_tok = self.expect("}")
        return Block(
            type=type_tok.value,
            labels=labels,
            attributes=attrs,
            blocks=blocks,
            span=SourceSpan(self.file_path, type_tok.line, end_tok.line),
            comment=comment,
        )

    # ── Expressions ──────────────────────────────────────────────────────────

    def parse_expr(self) -> Expr:
        return self.parse_conditional()

    def parse_conditional(self) -> Expr:
        cond = self.parse_or()
        # Allow newline before ? inside parenthesized expressions
        if self._peek_skip_nl_if_op("?"):
            self.skip_nl()
            self.expect("?")
            self.skip_nl()
            true_expr = self.parse_conditional()
            self.skip_nl()
            self.expect(":")
            self.skip_nl()
            false_expr = self.parse_conditional()
            return ConditionalExpr(
                cond,
                true_expr,
                false_expr,
                SourceSpan(self.file_path, cond.span.line, false_expr.span.end_line),
            )
        return cond

    def _peek_skip_nl_if_op(self, op: str) -> bool:
        if self.peek().kind == op:
            return True
        return False

    def parse_or(self) -> Expr:
        left = self.parse_and()
        while self.peek().kind == "||":
            op = self.advance().value
            self.skip_nl()
            right = self.parse_and()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_and(self) -> Expr:
        left = self.parse_equality()
        while self.peek().kind == "&&":
            op = self.advance().value
            self.skip_nl()
            right = self.parse_equality()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_equality(self) -> Expr:
        left = self.parse_comparison()
        while self.peek().kind in ("==", "!="):
            op = self.advance().value
            self.skip_nl()
            right = self.parse_comparison()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_comparison(self) -> Expr:
        left = self.parse_additive()
        while self.peek().kind in ("<", "<=", ">", ">="):
            op = self.advance().value
            self.skip_nl()
            right = self.parse_additive()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_additive(self) -> Expr:
        left = self.parse_multiplicative()
        while self.peek().kind in ("+", "-"):
            op = self.advance().value
            self.skip_nl()
            right = self.parse_multiplicative()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_multiplicative(self) -> Expr:
        left = self.parse_unary()
        while self.peek().kind in ("*", "/", "%"):
            op = self.advance().value
            self.skip_nl()
            right = self.parse_unary()
            left = BinaryExpr(
                op, left, right, SourceSpan(self.file_path, left.span.line, right.span.end_line)
            )
        return left

    def parse_unary(self) -> Expr:
        tok = self.peek()
        if tok.kind in ("-", "!"):
            self.advance()
            operand = self.parse_unary()
            return UnaryExpr(
                tok.kind, operand, SourceSpan(self.file_path, tok.line, operand.span.end_line)
            )
        return self.parse_postfix()

    def parse_postfix(self) -> Expr:
        expr = self.parse_primary()
        while True:
            tok = self.peek()
            if tok.kind == ".":
                self.advance()
                nxt = self.peek()
                if nxt.kind == "*":
                    self.advance()
                    expr = SplatExpr(
                        expr, full=False, span=SourceSpan(self.file_path, expr.span.line, nxt.line)
                    )
                elif nxt.kind == "IDENT":
                    self.advance()
                    expr = GetAttrExpr(
                        expr, nxt.value, SourceSpan(self.file_path, expr.span.line, nxt.line)
                    )
                elif nxt.kind == "NUMBER":
                    # Legacy tuple index: x.0
                    self.advance()
                    idx_val = int(nxt.value)
                    expr = IndexExpr(
                        expr,
                        LiteralExpr(idx_val, SourceSpan(self.file_path, nxt.line, nxt.line)),
                        SourceSpan(self.file_path, expr.span.line, nxt.line),
                    )
                else:
                    raise ParseError(f"Expected attribute name after '.', got {nxt.kind!r}", nxt.line)
            elif tok.kind == "[":
                self.advance()
                self.skip_nl()
                if self.peek().kind == "*" and self.peek(1).kind == "]":
                    self.advance()
                    end_tok = self.expect("]")
                    expr = SplatExpr(
                        expr,
                        full=True,
                        span=SourceSpan(self.file_path, expr.span.line, end_tok.line),
                    )
                else:
                    index_expr = self.parse_expr()
                    self.skip_nl()
                    end_tok = self.expect("]")
                    expr = IndexExpr(
                        expr,
                        index_expr,
                        SourceSpan(self.file_path, expr.span.line, end_tok.line),
                    )
            else:
                break
        return expr

    def parse_primary(self) -> Expr:
        tok = self.peek()
        if tok.kind == "NUMBER":
            self.advance()
            val: int | float
            if tok.value.startswith(("0x", "0X")):
                val = int(tok.value, 16)
            elif "." in tok.value or "e" in tok.value or "E" in tok.value:
                fval = float(tok.value)
                val = int(fval) if fval.is_integer() and "." not in tok.value and abs(fval) < 1e15 else fval
            else:
                val = int(tok.value)
            return LiteralExpr(val, SourceSpan(self.file_path, tok.line, tok.line))

        if tok.kind == "STRING":
            self.advance()
            return parse_template(tok.value, self.file_path, tok.line, is_heredoc=False)

        if tok.kind in ("HEREDOC", "HEREDOC_INDENTED"):
            self.advance()
            return parse_template(
                tok.value,
                self.file_path,
                tok.line,
                is_heredoc=True,
                indented_heredoc=(tok.kind == "HEREDOC_INDENTED"),
            )

        if tok.kind == "IDENT":
            # Check for provider::ns::fn(...) or fn(...)
            if self.peek(1).kind in ("(", "::"):
                return self.parse_call()
            self.advance()
            span = SourceSpan(self.file_path, tok.line, tok.line)
            if tok.value == "true":
                return LiteralExpr(True, span)
            if tok.value == "false":
                return LiteralExpr(False, span)
            if tok.value == "null":
                return LiteralExpr(None, span)
            return VarExpr(tok.value, span)

        if tok.kind == "(":
            self.advance()
            self.skip_nl()
            inner = self.parse_expr()
            self.skip_nl()
            self.expect(")")
            return inner

        if tok.kind == "[":
            return self.parse_tuple_or_for()

        if tok.kind == "{":
            return self.parse_object_or_for()

        raise ParseError(f"Unexpected token {tok.kind!r} in expression", tok.line)

    def parse_call(self) -> CallExpr:
        first = self.expect("IDENT")
        name_parts = [first.value]
        while self.peek().kind == "::":
            self.advance()
            name_parts.append(self.expect("IDENT").value)
        name = "::".join(name_parts)
        self.expect("(")
        args: list[Expr] = []
        expand_final = False
        while True:
            self.skip_nl()
            if self.peek().kind == ")":
                break
            args.append(self.parse_expr())
            self.skip_nl()
            if self.peek().kind == "ELLIPSIS":
                self.advance()
                expand_final = True
                self.skip_nl()
                if self.peek().kind == ",":
                    self.advance()
                self.skip_nl()
                break
            if self.peek().kind == ",":
                self.advance()
                continue
            break
        end_tok = self.expect(")")
        return CallExpr(
            name=name,
            args=tuple(args),
            expand_final=expand_final,
            span=SourceSpan(self.file_path, first.line, end_tok.line),
        )

    def parse_tuple_or_for(self) -> Expr:
        start_tok = self.expect("[")
        self.skip_nl()
        if self.peek().kind == "IDENT" and self.peek().value == "for":
            return self.parse_for_body(start_tok, is_object=False)
        items: list[Expr] = []
        while True:
            self.skip_nl()
            if self.peek().kind == "]":
                break
            items.append(self.parse_expr())
            self.skip_nl()
            if self.peek().kind == ",":
                self.advance()
                continue
            break
        end_tok = self.expect("]")
        return TupleExpr(tuple(items), SourceSpan(self.file_path, start_tok.line, end_tok.line))

    def parse_object_or_for(self) -> Expr:
        start_tok = self.expect("{")
        self.skip_nl()
        if self.peek().kind == "IDENT" and self.peek().value == "for":
            # Distinguish `{ for = 1 }` (object key named "for") from `{ for k in ... }`
            nxt = self.peek(1)
            if nxt.kind not in ("=", ":"):
                return self.parse_for_body(start_tok, is_object=True)
        items: list[ObjectItem] = []
        while True:
            self.skip_nl()
            if self.peek().kind == "}":
                break
            key_tok = self.peek()
            raw_ident_key: str | None = None
            if key_tok.kind == "IDENT" and self.peek(1).kind in ("=", ":"):
                self.advance()
                raw_ident_key = key_tok.value
                key_expr: Expr = LiteralExpr(
                    key_tok.value, SourceSpan(self.file_path, key_tok.line, key_tok.line)
                )
            elif key_tok.kind == "(":
                # Forced expression key: { (var.k) = "v" }
                self.advance()
                self.skip_nl()
                key_expr = self.parse_expr()
                self.skip_nl()
                self.expect(")")
            else:
                key_expr = self.parse_expr()
            self.skip_nl()
            if self.peek().kind in ("=", ":"):
                self.advance()
            else:
                raise ParseError(
                    f"Expected '=' or ':' in object literal, got {self.peek().kind!r}",
                    self.peek().line,
                )
            self.skip_nl()
            val_expr = self.parse_expr()
            items.append(ObjectItem(key=key_expr, value=val_expr, raw_ident_key=raw_ident_key))
            if self.peek().kind in (",", "NL"):
                while self.peek().kind in (",", "NL"):
                    self.advance()
                continue
            if self.peek().kind == "}":
                break
            raise ParseError(
                f"Expected ',' or newline in object literal, got {self.peek().kind!r}",
                self.peek().line,
            )
        end_tok = self.expect("}")
        return ObjectExpr(tuple(items), SourceSpan(self.file_path, start_tok.line, end_tok.line))

    def parse_for_body(self, start_tok: Token, is_object: bool) -> ForExpr:
        self.expect("IDENT")  # "for"
        self.skip_nl()
        first_var = self.expect("IDENT").value
        self.skip_nl()
        key_var: str | None = None
        val_var = first_var
        if self.peek().kind == ",":
            self.advance()
            self.skip_nl()
            key_var = first_var
            val_var = self.expect("IDENT").value
            self.skip_nl()
        in_tok = self.expect("IDENT")
        if in_tok.value != "in":
            raise ParseError(f"Expected 'in' in for expression, got {in_tok.kind!r}", in_tok.line)
        self.skip_nl()
        coll = self.parse_expr()
        self.skip_nl()
        self.expect(":")
        self.skip_nl()
        key_expr: Expr | None = None
        group = False
        if is_object:
            key_expr = self.parse_expr()
            self.skip_nl()
            self.expect("=>")
            self.skip_nl()
            val_expr = self.parse_expr()
            self.skip_nl()
            if self.peek().kind == "ELLIPSIS":
                self.advance()
                group = True
                self.skip_nl()
        else:
            val_expr = self.parse_expr()
            self.skip_nl()
        cond_expr: Expr | None = None
        if self.peek().kind == "IDENT" and self.peek().value == "if":
            self.advance()
            self.skip_nl()
            cond_expr = self.parse_expr()
            self.skip_nl()
        end_tok = self.expect("}" if is_object else "]")
        return ForExpr(
            key_var=key_var,
            val_var=val_var,
            coll=coll,
            key_expr=key_expr,
            val_expr=val_expr,
            cond_expr=cond_expr,
            is_object=is_object,
            group=group,
            span=SourceSpan(self.file_path, start_tok.line, end_tok.line),
        )


def parse_expression(src: str, file_path: str = "<expr>", line: int = 1) -> Expr:
    parser = _Parser(src, file_path)
    parser.skip_nl()
    expr = parser.parse_expr()
    parser.skip_nl()
    if parser.peek().kind != "EOF":
        tok = parser.peek()
        raise ParseError(f"Trailing token {tok.kind!r}", tok.line)
    # Adjust line offset when called from inside a template
    if line != 1 and expr.span.line == 1:
        return _shift_expr_line(expr, line - 1)
    return expr


def _shift_expr_line(expr: Expr, delta: int) -> Expr:
    return expr


def parse_hcl(src: str, file_path: str = "<input>") -> ParsedFile:
    """Parse native HCL2 text into a ParsedFile (never raises on syntax error)."""
    try:
        parser = _Parser(src, file_path)
        attrs, blocks = parser.parse_body("EOF")
        return ParsedFile(path=file_path, attributes=attrs, blocks=blocks)
    except ParseError as exc:
        return ParsedFile(
            path=file_path,
            diagnostics=[Diagnostic("error", exc.message, file_path, exc.line)],
        )


def _json_value_to_expr(val: Any, file_path: str) -> Expr:
    span = SourceSpan(file_path, 1, 1)
    if isinstance(val, str):
        if "${" in val or "%{" in val:
            return parse_template(val, file_path, 1, is_heredoc=True)
        return LiteralExpr(val, span)
    if isinstance(val, (bool, int, float)) or val is None:
        return LiteralExpr(val, span)
    if isinstance(val, list):
        return TupleExpr(tuple(_json_value_to_expr(x, file_path) for x in val), span)
    if isinstance(val, dict):
        items = tuple(
            ObjectItem(
                key=LiteralExpr(str(k), span),
                value=_json_value_to_expr(v, file_path),
                raw_ident_key=str(k),
            )
            for k, v in val.items()
        )
        return ObjectExpr(items, span)
    return LiteralExpr(val, span)


def _json_body_to_block(
    block_type: str, labels: list[str], body: dict[str, Any], file_path: str
) -> Block:
    span = SourceSpan(file_path, 1, 1)
    attrs: dict[str, Attr] = {}
    blocks: list[Block] = []
    for k, v in body.items():
        if k == "dynamic" and isinstance(v, dict):
            for dyn_label, dyn_body in v.items():
                items = dyn_body if isinstance(dyn_body, list) else [dyn_body]
                for item in items:
                    if isinstance(item, dict):
                        blocks.append(_json_body_to_block("dynamic", [dyn_label], item, file_path))
        elif k in ("lifecycle", "content", "provisioner", "connection", "validation", "precondition", "postcondition", "backend", "required_providers") and isinstance(v, (dict, list)):
            items = v if isinstance(v, list) else [v]
            for item in items:
                if isinstance(item, dict):
                    blocks.append(_json_body_to_block(k, [], item, file_path))
        else:
            expr = _json_value_to_expr(v, file_path)
            attrs[k] = Attr(name=k, expr=expr, raw=json.dumps(v), span=span)
    return Block(type=block_type, labels=labels, attributes=attrs, blocks=blocks, span=span)


def parse_hcl_json(src: str, file_path: str = "<input.json>") -> ParsedFile:
    """Parse .tf.json / .tofu.json / .tfvars.json into a ParsedFile."""
    try:
        data = json.loads(src)
    except json.JSONDecodeError as exc:
        return ParsedFile(
            path=file_path,
            diagnostics=[Diagnostic("error", f"Invalid JSON: {exc.msg}", file_path, exc.lineno)],
        )
    if not isinstance(data, dict):
        return ParsedFile(
            path=file_path,
            diagnostics=[Diagnostic("error", "Top-level JSON must be an object", file_path, 1)],
        )

    span = SourceSpan(file_path, 1, 1)
    if file_path.endswith(".tfvars.json"):
        attrs = {
            k: Attr(name=k, expr=_json_value_to_expr(v, file_path), raw=json.dumps(v), span=span)
            for k, v in data.items()
        }
        return ParsedFile(path=file_path, attributes=attrs)

    blocks: list[Block] = []
    attrs = {}
    for top_key, top_val in data.items():
        if top_key in ("resource", "data") and isinstance(top_val, dict):
            for rtype, instances in top_val.items():
                if not isinstance(instances, dict):
                    continue
                for rname, bodies in instances.items():
                    body_list = bodies if isinstance(bodies, list) else [bodies]
                    for body in body_list:
                        if isinstance(body, dict):
                            blocks.append(_json_body_to_block(top_key, [rtype, rname], body, file_path))
        elif top_key in ("module", "variable", "output", "provider") and isinstance(top_val, dict):
            for label, bodies in top_val.items():
                body_list = bodies if isinstance(bodies, list) else [bodies]
                for body in body_list:
                    if isinstance(body, dict):
                        blocks.append(_json_body_to_block(top_key, [label], body, file_path))
        elif top_key in ("locals", "terraform", "moved", "import", "removed"):
            body_list = top_val if isinstance(top_val, list) else [top_val]
            for body in body_list:
                if isinstance(body, dict):
                    blocks.append(_json_body_to_block(top_key, [], body, file_path))
        else:
            attrs[top_key] = Attr(
                name=top_key,
                expr=_json_value_to_expr(top_val, file_path),
                raw=json.dumps(top_val),
                span=span,
            )
    return ParsedFile(path=file_path, attributes=attrs, blocks=blocks)


def parse_file(path: Path) -> ParsedFile:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.name.endswith(".json"):
        return parse_hcl_json(text, str(path))
    return parse_hcl(text, str(path))


def parse_expr_string(src: str, file_path: str = "<expr>") -> Expr:
    return parse_expression(src, file_path)


def parse_template_string(src: str, file_path: str = "<template>") -> Expr:
    return parse_template(src, file_path, 1, is_heredoc=True)


def parse_tfvars_file(path: Path) -> tuple[dict[str, Attr], list[Diagnostic]]:
    pf = parse_file(path)
    return pf.attributes, pf.diagnostics

