"""OpenTofu / Terraform built-in function library (130+ functions).

Handles unknown propagation, sensitivity tainting, value-flow provenance,
and sandboxed filesystem access.
"""

from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import io
import ipaddress
import itertools
import json
import math
import os
import posixpath
import re
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from yuba.values import (
    NULL_VAL,
    TValue,
    from_python,
    normalize_number,
    to_bool,
    to_number,
    to_string,
    tvalue_equals,
)


class FunctionError(Exception):
    """Raised when a built-in function fails (caught by try()/can())."""


@dataclass
class EvalContext:
    """Context passed into filesystem/template functions."""

    module_dir: Path
    root_dir: Path
    render_template: Callable[[str, dict[str, TValue], str], TValue] | None = None
    # Extra readable trees besides root_dir: a module's own directory (local `../shared` or fetched).
    extra_roots: tuple[Path, ...] = ()
    # Results must not depend on the time or on where the repository is checked out.
    deterministic: bool = False


def _combine_meta(args: list[TValue], *, deep: bool = True) -> tuple[bool, frozenset[str]]:
    sens = False
    refs: set[str] = set()
    for a in args:
        sens = sens or (a.has_sensitive() if deep else a.sensitive)
        refs.update(a.all_refs() if deep else a.refs)
    return sens, frozenset(refs)


def _check_unknown(args: list[TValue]) -> TValue | None:
    if any(a.unknown for a in args):
        sens, refs = _combine_meta(args)
        return TValue(unknown=True, sensitive=sens, refs=refs)
    return None


def _as_num(tv: TValue) -> int | float:
    v = to_number(tv).val
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    raise FunctionError(f"expected number, got {type(v).__name__}")


def _as_str(tv: TValue) -> str:
    return str(to_string(tv).val)


def _as_list(tv: TValue) -> tuple[TValue, ...]:
    if not isinstance(tv.val, tuple):
        raise FunctionError(f"expected list/tuple/set, got {type(tv.val).__name__}")
    return tv.val


def _as_map(tv: TValue) -> dict[str, TValue]:
    if not isinstance(tv.val, dict):
        raise FunctionError(f"expected map/object, got {type(tv.val).__name__}")
    return tv.val


def _sandbox_path(raw_path: str, ctx: EvalContext) -> Path:
    """Resolve a path inside the workspace root, preventing path traversal."""
    p = Path(raw_path)
    if not p.is_absolute():
        p = ctx.root_dir / p
    resolved = p.resolve()
    for allowed in (ctx.root_dir, *ctx.extra_roots):
        if resolved.is_relative_to(allowed.resolve()):
            return resolved
    raise FunctionError(f"path escapes workspace root: {raw_path}")


# --- Numeric functions ---


def fn_abs(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=normalize_number(abs(_as_num(args[0]))), sensitive=sens, refs=refs)


def fn_ceil(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=math.ceil(_as_num(args[0])), sensitive=sens, refs=refs)


def fn_floor(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=math.floor(_as_num(args[0])), sensitive=sens, refs=refs)


def fn_log(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(
        val=normalize_number(math.log(_as_num(args[0]), _as_num(args[1]))),
        sensitive=sens,
        refs=refs,
    )


def fn_max(args: list[TValue], _ctx: EvalContext) -> TValue:
    if not args:
        raise FunctionError("max requires at least one argument")
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=normalize_number(max(_as_num(a) for a in args)), sensitive=sens, refs=refs)


def fn_min(args: list[TValue], _ctx: EvalContext) -> TValue:
    if not args:
        raise FunctionError("min requires at least one argument")
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=normalize_number(min(_as_num(a) for a in args)), sensitive=sens, refs=refs)


def fn_parseint(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    s = _as_str(args[0]).strip()
    base = int(_as_num(args[1]))
    if base < 2 or base > 62:
        raise FunctionError(f"invalid base {base}")
    if base <= 36:
        return TValue(val=int(s, base), sensitive=sens, refs=refs)
    # Base 37..62
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    val = 0
    for ch in s:
        idx = alphabet.find(ch)
        if idx < 0 or idx >= base:
            raise FunctionError(f"invalid digit {ch!r} for base {base}")
        val = val * base + idx
    return TValue(val=-val if neg else val, sensitive=sens, refs=refs)


def fn_pow(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=normalize_number(_as_num(args[0]) ** _as_num(args[1])), sensitive=sens, refs=refs)


def fn_signum(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    n = _as_num(args[0])
    return TValue(val=(1 if n > 0 else -1 if n < 0 else 0), sensitive=sens, refs=refs)


# --- String functions ---


def fn_chomp(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    s = _as_str(args[0])
    return TValue(val=re.sub(r"(\r\n|\n|\r)+$", "", s), sensitive=sens, refs=refs)


def fn_endswith(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).endswith(_as_str(args[1])), sensitive=sens, refs=refs)


def _hcl_format_single(fmt: str, values: list[TValue]) -> str:
    """Subset-complete implementation of OpenTofu's Go-style format()."""
    out: list[str] = []
    i = 0
    arg_idx = 0
    n = len(fmt)
    spec_re = re.compile(r"%(\[(\d+)\])?([+#\- 0]*)(\d+)?(\.\d+)?([v%tbdoxXUeEfFgGsq#])")
    while i < n:
        if fmt[i] != "%":
            out.append(fmt[i])
            i += 1
            continue
        if i + 1 < n and fmt[i + 1] == "%":
            out.append("%")
            i += 2
            continue
        m = spec_re.match(fmt, i)
        if not m:
            out.append(fmt[i])
            i += 1
            continue
        explicit_idx = m.group(2)
        flags = m.group(3) or ""
        width = m.group(4) or ""
        prec = m.group(5) or ""
        verb = m.group(6)
        if verb == "#":
            # %#v -> json
            if m.end() < n and fmt[m.end()] == "v":
                verb = "#v"
                i = m.end() + 1
            else:
                out.append(m.group(0))
                i = m.end()
                continue
        else:
            i = m.end()

        if explicit_idx is not None:
            idx = int(explicit_idx) - 1
            arg_idx = idx + 1
        else:
            idx = arg_idx
            arg_idx += 1
        if idx < 0 or idx >= len(values):
            raise FunctionError(f"format argument index {idx + 1} out of range")
        tv = values[idx]
        if verb == "s":
            s = _as_str(tv)
            py_fmt = f"%{flags}{width}{prec}s"
            out.append(py_fmt % s if (width or prec) else s)
        elif verb == "q":
            out.append(json.dumps(_as_str(tv)))
        elif verb == "t":
            out.append("true" if to_bool(tv).val else "false")
        elif verb == "d":
            py_fmt = f"%{flags}{width}{prec}d"
            out.append(py_fmt % int(_as_num(tv)))
        elif verb == "b":
            out.append(bin(int(_as_num(tv)))[2:])
        elif verb == "o":
            out.append(oct(int(_as_num(tv)))[2:])
        elif verb in ("x", "X"):
            py_fmt = f"%{flags}{width}{prec}{verb}"
            out.append(py_fmt % int(_as_num(tv)))
        elif verb in ("e", "E", "f", "F", "g", "G"):
            py_fmt = f"%{flags}{width}{prec}{verb}"
            out.append(py_fmt % float(_as_num(tv)))
        elif verb in ("v", "#v"):
            if verb == "#v" or tv.is_list or tv.is_map:
                out.append(json.dumps(tv.to_raw(scrub_sensitive=False), sort_keys=True))
            else:
                out.append(_as_str(tv))
        else:
            out.append(_as_str(tv))
    return "".join(out)


def fn_format(args: list[TValue], _ctx: EvalContext) -> TValue:
    if not args:
        raise FunctionError("format requires at least 1 argument")
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args)
    fmt = _as_str(args[0])
    return TValue(val=_hcl_format_single(fmt, args[1:]), sensitive=sens, refs=refs)


def fn_formatlist(args: list[TValue], _ctx: EvalContext) -> TValue:
    if not args:
        raise FunctionError("formatlist requires at least 1 argument")
    if args[0].unknown:
        sens, refs = _combine_meta(args)
        return TValue(unknown=True, sensitive=sens, refs=refs)
    fmt = _as_str(args[0])
    list_len: int | None = None
    for a in args[1:]:
        if a.unknown:
            sens, refs = _combine_meta(args)
            return TValue(unknown=True, sensitive=sens, refs=refs)
        if a.is_list:
            if list_len is None:
                list_len = len(a.val)
            elif len(a.val) != list_len:
                raise FunctionError("formatlist list arguments must have the same length")
    if list_len is None:
        sens, refs = _combine_meta(args)
        return TValue(val=(TValue(val=_hcl_format_single(fmt, args[1:]), sensitive=sens, refs=refs),))
    items: list[TValue] = []
    for idx in range(list_len):
        row = [a.val[idx] if a.is_list else a for a in args[1:]]
        row_sens, row_refs = _combine_meta([args[0], *row])
        if any(r.unknown for r in row):
            items.append(TValue(unknown=True, sensitive=row_sens, refs=row_refs))
        else:
            items.append(TValue(val=_hcl_format_single(fmt, row), sensitive=row_sens, refs=row_refs))
    return TValue(val=tuple(items), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_indent(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    spaces = int(_as_num(args[0]))
    s = _as_str(args[1])
    lines = s.split("\n")
    if len(lines) <= 1:
        return TValue(val=s, sensitive=sens, refs=refs)
    pad = " " * spaces
    res = lines[0] + "\n" + "\n".join(pad + ln for ln in lines[1:])
    return TValue(val=res, sensitive=sens, refs=refs)


def fn_join(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sep = _as_str(args[0])
    parts: list[str] = []
    sens = args[0].sensitive
    refs: set[str] = set(args[0].refs)
    for lst in args[1:]:
        sens = sens or lst.sensitive
        refs.update(lst.refs)
        for item in _as_list(lst):
            sens = sens or item.sensitive
            refs.update(item.all_refs())
            if item.unknown:
                return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
            parts.append(_as_str(item))
    return TValue(val=sep.join(parts), sensitive=sens, refs=frozenset(refs))


def fn_lower(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).lower(), sensitive=sens, refs=refs)


def fn_upper(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).upper(), sensitive=sens, refs=refs)


def fn_title(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).title(), sensitive=sens, refs=refs)


def fn_strrev(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0])[::-1], sensitive=sens, refs=refs)


def fn_startswith(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).startswith(_as_str(args[1])), sensitive=sens, refs=refs)


def fn_strcontains(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[1]) in _as_str(args[0]), sensitive=sens, refs=refs)


def fn_replace(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    s = _as_str(args[0])
    sub = _as_str(args[1])
    rep = _as_str(args[2])
    if len(sub) >= 2 and sub.startswith("/") and sub.endswith("/"):
        pattern = sub[1:-1]
        # Convert Go-style $1 backreferences to Python \g<1>
        py_rep = re.sub(r"\$(\d+)", r"\\g<\1>", rep)
        res = re.sub(pattern, py_rep, s)
    else:
        res = s.replace(sub, rep)
    return TValue(val=res, sensitive=sens, refs=refs)


def fn_regex(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    pattern = _as_str(args[0])
    text = _as_str(args[1])
    m = re.search(pattern, text)
    if not m:
        raise FunctionError(f"pattern {pattern!r} did not match")
    if m.groupdict():
        return TValue(
            val={k: TValue(val=v, sensitive=sens, refs=refs) for k, v in m.groupdict().items()},
            sensitive=sens,
            refs=refs,
        )
    if m.groups():
        return TValue(
            val=tuple(TValue(val=g, sensitive=sens, refs=refs) for g in m.groups()),
            sensitive=sens,
            refs=refs,
        )
    return TValue(val=m.group(0), sensitive=sens, refs=refs)


def fn_regexall(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    pattern = _as_str(args[0])
    text = _as_str(args[1])
    matches = list(re.finditer(pattern, text))
    out: list[TValue] = []
    for m in matches:
        if m.groupdict():
            out.append(TValue(val={k: TValue(val=v, sensitive=sens, refs=refs) for k, v in m.groupdict().items()}))
        elif m.groups():
            out.append(TValue(val=tuple(TValue(val=g, sensitive=sens, refs=refs) for g in m.groups())))
        else:
            out.append(TValue(val=m.group(0), sensitive=sens, refs=refs))
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


def fn_split(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    sep = _as_str(args[0])
    s = _as_str(args[1])
    parts = list(s) if sep == "" else s.split(sep)
    return TValue(
        val=tuple(TValue(val=p, sensitive=sens, refs=refs) for p in parts),
        sensitive=sens,
        refs=refs,
    )


def fn_substr(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    s = _as_str(args[0])
    offset = int(_as_num(args[1]))
    length = int(_as_num(args[2]))
    if offset < 0:
        offset = max(0, len(s) + offset)
    if length < 0:
        res = s[offset:]
    else:
        res = s[offset : offset + length]
    return TValue(val=res, sensitive=sens, refs=refs)


def fn_trim(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).strip(_as_str(args[1])), sensitive=sens, refs=refs)


def fn_trimprefix(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).removeprefix(_as_str(args[1])), sensitive=sens, refs=refs)


def fn_trimsuffix(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).removesuffix(_as_str(args[1])), sensitive=sens, refs=refs)


def fn_trimspace(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=_as_str(args[0]).strip(), sensitive=sens, refs=refs)


def fn_templatestring(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    if ctx.render_template is None:
        raise FunctionError("template rendering not available")
    tpl = _as_str(args[0])
    vars_map = _as_map(args[1]) if len(args) > 1 else {}
    res = ctx.render_template(tpl, vars_map, "<templatestring>")
    return res.with_refs(args[0].refs).mark_sensitive(res.sensitive or args[0].sensitive)


# --- Collection functions ---


def fn_alltrue(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    sens = args[0].sensitive
    refs: set[str] = set(args[0].refs)
    any_unk = False
    for it in items:
        sens = sens or it.sensitive
        refs.update(it.refs)
        if it.unknown:
            any_unk = True
        elif not to_bool(it).val:
            return TValue(val=False, sensitive=sens, refs=frozenset(refs))
    if any_unk:
        return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
    return TValue(val=True, sensitive=sens, refs=frozenset(refs))


def fn_anytrue(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    sens = args[0].sensitive
    refs: set[str] = set(args[0].refs)
    any_unk = False
    for it in items:
        sens = sens or it.sensitive
        refs.update(it.refs)
        if it.unknown:
            any_unk = True
        elif to_bool(it).val:
            return TValue(val=True, sensitive=sens, refs=frozenset(refs))
    if any_unk:
        return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
    return TValue(val=False, sensitive=sens, refs=frozenset(refs))


def fn_chunklist(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    size = int(_as_num(args[1]))
    if size < 0:
        raise FunctionError("chunklist size must be non-negative")
    sens = args[0].sensitive or args[1].sensitive
    refs = args[0].refs | args[1].refs
    if size == 0:
        return TValue(val=(TValue(val=items),), sensitive=sens, refs=refs)
    chunks = tuple(TValue(val=items[i : i + size]) for i in range(0, len(items), size))
    return TValue(val=chunks, sensitive=sens, refs=refs)


def fn_coalesce(args: list[TValue], _ctx: EvalContext) -> TValue:
    refs: set[str] = set()
    sens = False
    for a in args:
        sens = sens or a.sensitive
        if a.unknown:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs) | a.all_refs())
        if a.val is not None and a.val != "":
            return a.with_refs(refs).mark_sensitive(sens)
        refs.update(a.refs)
    raise FunctionError("coalesce: all arguments are null or empty")


def fn_coalescelist(args: list[TValue], _ctx: EvalContext) -> TValue:
    refs: set[str] = set()
    sens = False
    for a in args:
        sens = sens or a.sensitive
        if a.unknown:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs) | a.all_refs())
        if a.is_list and len(a.val) > 0:
            return a.with_refs(refs).mark_sensitive(sens)
        refs.update(a.refs)
    raise FunctionError("coalescelist: all arguments are empty")


def fn_compact(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    out: list[TValue] = []
    for it in items:
        if it.unknown:
            sens, refs = _combine_meta(args)
            return TValue(unknown=True, sensitive=sens, refs=refs)
        if it.val is not None and it.val != "":
            out.append(it)
    return TValue(val=tuple(out), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_concat(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    out: list[TValue] = []
    sens = False
    refs: set[str] = set()
    for a in args:
        sens = sens or a.sensitive
        refs.update(a.refs)
        out.extend(_as_list(a))
    return TValue(val=tuple(out), sensitive=sens, refs=frozenset(refs))


def fn_contains(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    needle = args[1]
    sens = args[0].sensitive or needle.sensitive
    refs: set[str] = set(args[0].refs | needle.refs)
    any_unk = False
    for it in items:
        eq = tvalue_equals(it, needle)
        sens = sens or eq.sensitive
        refs.update(eq.refs)
        if eq.unknown:
            any_unk = True
        elif eq.val:
            return TValue(val=True, sensitive=sens, refs=frozenset(refs))
    if any_unk:
        return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
    return TValue(val=False, sensitive=sens, refs=frozenset(refs))


def fn_distinct(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    out: list[TValue] = []
    for it in items:
        if it.unknown:
            sens, refs = _combine_meta(args)
            return TValue(unknown=True, sensitive=sens, refs=refs)
        if not any(tvalue_equals(existing, it).val for existing in out):
            out.append(it)
    return TValue(val=tuple(out), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_element(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    if not items:
        raise FunctionError("element: list is empty")
    idx = int(_as_num(args[1])) % len(items)
    chosen = items[idx]
    return chosen.with_refs(args[0].refs | args[1].refs).mark_sensitive(
        chosen.sensitive or args[0].sensitive or args[1].sensitive
    )


def fn_flatten(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    out: list[TValue] = []

    def _walk(tv: TValue) -> None:
        if tv.is_list:
            for it in tv.val:
                _walk(it.with_refs(tv.refs).mark_sensitive(it.sensitive or tv.sensitive))
        else:
            out.append(tv)

    _walk(args[0])
    return TValue(val=tuple(out), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_index(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    needle = args[1]
    sens = args[0].sensitive or needle.sensitive
    refs: set[str] = set(args[0].refs | needle.refs)
    for i, it in enumerate(items):
        eq = tvalue_equals(it, needle)
        sens = sens or eq.sensitive
        refs.update(eq.refs)
        if eq.unknown:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
        if eq.val:
            return TValue(val=i, sensitive=sens, refs=frozenset(refs))
    raise FunctionError("index: item not found")


def fn_keys(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    m = _as_map(args[0])
    return TValue(
        val=tuple(TValue(val=k) for k in sorted(m.keys())),
        sensitive=args[0].sensitive,
        refs=args[0].refs,
    )


def fn_values(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    m = _as_map(args[0])
    return TValue(
        val=tuple(m[k] for k in sorted(m.keys())),
        sensitive=args[0].sensitive,
        refs=args[0].refs,
    )


def fn_length(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    v = args[0]
    if v.is_string or v.is_list or v.is_map:
        return TValue(val=len(v.val), sensitive=v.sensitive, refs=v.refs)
    raise FunctionError(f"length not supported for {type(v.val).__name__}")


def fn_lookup(args: list[TValue], _ctx: EvalContext) -> TValue:
    if len(args) < 2:
        raise FunctionError("lookup requires 2 or 3 arguments")
    if args[0].unknown or args[1].unknown:
        sens, refs = _combine_meta(args[:2])
        return TValue(unknown=True, sensitive=sens, refs=refs)
    m = _as_map(args[0])
    key = _as_str(args[1])
    base_sens = args[0].sensitive or args[1].sensitive
    base_refs = args[0].refs | args[1].refs
    if key in m:
        chosen = m[key]
        return chosen.with_refs(base_refs).mark_sensitive(chosen.sensitive or base_sens)
    if len(args) >= 3:
        return args[2].with_refs(base_refs).mark_sensitive(args[2].sensitive or base_sens)
    raise FunctionError(f"lookup: key {key!r} not found")


def fn_matchkeys(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    vals = _as_list(args[0])
    keys = _as_list(args[1])
    search = _as_list(args[2])
    if len(vals) != len(keys):
        raise FunctionError("matchkeys: valueslist and keyslist must have equal length")
    out: list[TValue] = []
    for v, k in zip(vals, keys, strict=True):
        if any(tvalue_equals(k, s).val for s in search):
            out.append(v)
    return TValue(
        val=tuple(out),
        sensitive=args[0].sensitive or args[1].sensitive or args[2].sensitive,
        refs=args[0].refs | args[1].refs | args[2].refs,
    )


def fn_merge(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    merged: dict[str, TValue] = {}
    sens = False
    refs: set[str] = set()
    for a in args:
        if a.is_null:
            continue
        sens = sens or a.sensitive
        refs.update(a.refs)
        for k, v in _as_map(a).items():
            merged[k] = v.with_refs(a.refs).mark_sensitive(v.sensitive or a.sensitive)
    return TValue(val=merged, sensitive=sens, refs=frozenset(refs))


def fn_one(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    if len(items) == 0:
        return TValue(val=None, sensitive=args[0].sensitive, refs=args[0].refs)
    if len(items) == 1:
        it = items[0]
        return it.with_refs(args[0].refs).mark_sensitive(it.sensitive or args[0].sensitive)
    raise FunctionError(f"one: expected 0 or 1 elements, got {len(items)}")


def fn_range(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    start: int | float
    limit: int | float
    step: int | float
    if len(args) == 1:
        start, limit, step = 0, _as_num(args[0]), 1
    elif len(args) == 2:
        start, limit, step = _as_num(args[0]), _as_num(args[1]), 1
        if start > limit:
            step = -1
    elif len(args) == 3:
        start, limit, step = _as_num(args[0]), _as_num(args[1]), _as_num(args[2])
    else:
        raise FunctionError("range takes 1 to 3 arguments")
    if step == 0:
        raise FunctionError("range step cannot be 0")
    out: list[TValue] = []
    cur = start
    guard = 0
    while (step > 0 and cur < limit) or (step < 0 and cur > limit):
        out.append(TValue(val=normalize_number(cur)))
        cur += step
        guard += 1
        if guard > 100000:
            raise FunctionError("range exceeded safety bound")
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


def fn_reverse(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    return TValue(val=tuple(reversed(items)), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_setintersection(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    if not args:
        return TValue(val=())
    sets = [_as_list(a) for a in args]
    out: list[TValue] = []
    for it in sets[0]:
        if all(any(tvalue_equals(it, other).val for other in s) for s in sets[1:]):
            if not any(tvalue_equals(it, e).val for e in out):
                out.append(it)
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


def fn_setproduct(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    lists = [_as_list(a) for a in args]
    prod = tuple(TValue(val=tuple(combo)) for combo in itertools.product(*lists))
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=prod, sensitive=sens, refs=refs)


def fn_setsubtract(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    a_items = _as_list(args[0])
    b_items = _as_list(args[1])
    out: list[TValue] = []
    for it in a_items:
        if not any(tvalue_equals(it, b).val for b in b_items):
            if not any(tvalue_equals(it, e).val for e in out):
                out.append(it)
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


def fn_setunion(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    out: list[TValue] = []
    for a in args:
        for it in _as_list(a):
            if not any(tvalue_equals(it, e).val for e in out):
                out.append(it)
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


def fn_slice(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    start = int(_as_num(args[1]))
    end = int(_as_num(args[2]))
    if start < 0 or end < start or end > len(items):
        raise FunctionError(f"slice indices [{start}:{end}] out of range for len {len(items)}")
    return TValue(
        val=items[start:end],
        sensitive=args[0].sensitive or args[1].sensitive or args[2].sensitive,
        refs=args[0].refs | args[1].refs | args[2].refs,
    )


def fn_sort(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    if any(i.unknown for i in items):
        sens, refs = _combine_meta(args)
        return TValue(unknown=True, sensitive=sens, refs=refs)
    sorted_items = tuple(sorted(items, key=lambda x: _as_str(x)))
    return TValue(val=sorted_items, sensitive=args[0].sensitive, refs=args[0].refs)


def fn_sum(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    items = _as_list(args[0])
    if not items:
        raise FunctionError("sum: cannot sum empty list")
    total: int | float = 0
    sens = args[0].sensitive
    refs: set[str] = set(args[0].refs)
    for it in items:
        sens = sens or it.sensitive
        refs.update(it.refs)
        if it.unknown:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
        total += _as_num(it)
    return TValue(val=normalize_number(total), sensitive=sens, refs=frozenset(refs))


def fn_transpose(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    m = _as_map(args[0])
    out: dict[str, list[TValue]] = {}
    for k in sorted(m.keys()):
        for item in _as_list(m[k]):
            iv = _as_str(item)
            out.setdefault(iv, []).append(TValue(val=k, sensitive=item.sensitive, refs=item.refs))
    return TValue(
        val={k: TValue(val=tuple(sorted(v, key=lambda x: str(x.val)))) for k, v in out.items()},
        sensitive=args[0].sensitive,
        refs=args[0].refs,
    )


def fn_zipmap(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    keys = _as_list(args[0])
    vals = _as_list(args[1])
    if len(keys) != len(vals):
        raise FunctionError("zipmap: keys and values lists must have equal length")
    out: dict[str, TValue] = {}
    for k, v in zip(keys, vals, strict=True):
        if k.unknown:
            sens, refs = _combine_meta(args)
            return TValue(unknown=True, sensitive=sens, refs=refs)
        out[_as_str(k)] = v.with_refs(k.refs).mark_sensitive(v.sensitive or k.sensitive)
    return TValue(
        val=out,
        sensitive=args[0].sensitive or args[1].sensitive,
        refs=args[0].refs | args[1].refs,
    )


# --- Encoding functions ---


def fn_base64decode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    raw = base64.b64decode(_as_str(args[0])).decode("utf-8")
    return TValue(val=raw, sensitive=sens, refs=refs)


def fn_base64encode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    enc = base64.b64encode(_as_str(args[0]).encode("utf-8")).decode("ascii")
    return TValue(val=enc, sensitive=sens, refs=refs)


def fn_base64gzip(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    data = gzip.compress(_as_str(args[0]).encode("utf-8"), mtime=0)
    return TValue(val=base64.b64encode(data).decode("ascii"), sensitive=sens, refs=refs)


def fn_csvdecode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    reader = csv.DictReader(io.StringIO(_as_str(args[0])))
    rows = [
        TValue(val={k: TValue(val=v, sensitive=sens, refs=refs) for k, v in row.items()})
        for row in reader
    ]
    return TValue(val=tuple(rows), sensitive=sens, refs=refs)


def fn_jsondecode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    parsed = json.loads(_as_str(args[0]))
    return from_python(parsed, sensitive=sens, refs=refs)


def fn_jsonencode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].has_unknown():
        sens, refs = _combine_meta(args)
        return TValue(unknown=True, sensitive=sens, refs=refs)
    sens, refs = _combine_meta(args)
    encoded = json.dumps(args[0].to_raw(scrub_sensitive=False), separators=(",", ":"), sort_keys=True)
    return TValue(val=encoded, sensitive=sens, refs=refs)


def fn_textdecodebase64(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    raw = base64.b64decode(_as_str(args[0])).decode(_as_str(args[1]))
    return TValue(val=raw, sensitive=sens, refs=refs)


def fn_textencodebase64(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    enc = base64.b64encode(_as_str(args[0]).encode(_as_str(args[1]))).decode("ascii")
    return TValue(val=enc, sensitive=sens, refs=refs)


def fn_urlencode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=urllib.parse.quote_plus(_as_str(args[0]), safe=""), sensitive=sens, refs=refs)


def fn_urldecode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=urllib.parse.unquote_plus(_as_str(args[0])), sensitive=sens, refs=refs)


def fn_yamldecode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    parsed = yaml.safe_load(_as_str(args[0]))
    return from_python(parsed, sensitive=sens, refs=refs)


def fn_yamlencode(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].has_unknown():
        sens, refs = _combine_meta(args)
        return TValue(unknown=True, sensitive=sens, refs=refs)
    sens, refs = _combine_meta(args)
    encoded = yaml.safe_dump(args[0].to_raw(scrub_sensitive=False), sort_keys=True)
    return TValue(val=encoded, sensitive=sens, refs=refs)


# --- Filesystem functions (sandboxed) ---


def fn_abspath(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    p = _sandbox_path(_as_str(args[0]), ctx)
    val = Path(os.path.relpath(p, ctx.root_dir)).as_posix() if ctx.deterministic else str(p)
    return TValue(val=val, sensitive=sens, refs=refs)


def fn_dirname(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=posixpath.dirname(_as_str(args[0])), sensitive=sens, refs=refs)


def fn_basename(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    return TValue(val=posixpath.basename(_as_str(args[0])), sensitive=sens, refs=refs)


def fn_pathexpand(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    path = _as_str(args[0])
    return TValue(val=path if ctx.deterministic else os.path.expanduser(path), sensitive=sens, refs=refs)


def fn_file(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    p = _sandbox_path(_as_str(args[0]), ctx)
    return TValue(val=p.read_text(encoding="utf-8"), sensitive=sens, refs=refs)


def fn_fileexists(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    try:
        p = _sandbox_path(_as_str(args[0]), ctx)
        return TValue(val=p.is_file(), sensitive=sens, refs=refs)
    except FunctionError:
        return TValue(val=False, sensitive=sens, refs=refs)


def fn_filebase64(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    p = _sandbox_path(_as_str(args[0]), ctx)
    return TValue(val=base64.b64encode(p.read_bytes()).decode("ascii"), sensitive=sens, refs=refs)


def fn_fileset(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    base = _sandbox_path(_as_str(args[0]), ctx)
    pattern = _as_str(args[1])
    matches = sorted(
        str(p.relative_to(base).as_posix())
        for p in base.glob(pattern)
        if p.is_file()
    )
    return TValue(val=tuple(TValue(val=m) for m in matches), sensitive=sens, refs=refs)


def fn_templatefile(args: list[TValue], ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    if ctx.render_template is None:
        raise FunctionError("templatefile rendering not available")
    p = _sandbox_path(_as_str(args[0]), ctx)
    tpl = p.read_text(encoding="utf-8")
    vars_map = _as_map(args[1]) if len(args) > 1 else {}
    res = ctx.render_template(tpl, vars_map, str(p))
    return res.with_refs(args[0].refs).mark_sensitive(res.sensitive or args[0].sensitive)


# --- Date & Time functions ---


def _parse_rfc3339(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def _parse_go_duration(s: str) -> timedelta:
    neg = s.startswith("-")
    if neg or s.startswith("+"):
        s = s[1:]
    total_sec = 0.0
    pos = 0
    unit_re = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
    mult = {
        "ns": 1e-9,
        "us": 1e-6,
        "µs": 1e-6,
        "ms": 1e-3,
        "s": 1.0,
        "m": 60.0,
        "h": 3600.0,
    }
    while pos < len(s):
        m = unit_re.match(s, pos)
        if not m:
            raise FunctionError(f"invalid duration {s!r}")
        total_sec += float(m.group(1)) * mult[m.group(2)]
        pos = m.end()
    return timedelta(seconds=-total_sec if neg else total_sec)


def fn_formatdate(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    spec = _as_str(args[0])
    dt = _parse_rfc3339(_as_str(args[1]))
    replacements = [
        ("YYYY", f"{dt.year:04d}"),
        ("YY", f"{dt.year % 100:02d}"),
        ("MMMM", dt.strftime("%B")),
        ("MMM", dt.strftime("%b")),
        ("MM", f"{dt.month:02d}"),
        ("M", str(dt.month)),
        ("DD", f"{dt.day:02d}"),
        ("D", str(dt.day)),
        ("EEEE", dt.strftime("%A")),
        ("EEE", dt.strftime("%a")),
        ("HH", f"{dt.hour:02d}"),
        ("H", str(dt.hour)),
        ("hh", dt.strftime("%I")),
        ("mm", f"{dt.minute:02d}"),
        ("m", str(dt.minute)),
        ("ss", f"{dt.second:02d}"),
        ("s", str(dt.second)),
        ("AA", dt.strftime("%p")),
        ("aa", dt.strftime("%p").lower()),
        ("ZZZZ", dt.strftime("%z") or "+0000"),
        ("Z", "Z" if dt.utcoffset() == timedelta(0) else dt.strftime("%z")),
    ]
    out = []
    i = 0
    while i < len(spec):
        if spec[i] == "'":
            end = spec.find("'", i + 1)
            if end == -1:
                out.append(spec[i + 1 :])
                break
            out.append(spec[i + 1 : end])
            i = end + 1
            continue
        matched = False
        for tok, val in replacements:
            if spec.startswith(tok, i):
                out.append(val)
                i += len(tok)
                matched = True
                break
        if not matched:
            out.append(spec[i])
            i += 1
    return TValue(val="".join(out), sensitive=sens, refs=refs)


def fn_timeadd(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    dt = _parse_rfc3339(_as_str(args[0])) + _parse_go_duration(_as_str(args[1]))
    out = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return TValue(val=out, sensitive=sens, refs=refs)


def fn_timecmp(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    a = _parse_rfc3339(_as_str(args[0]))
    b = _parse_rfc3339(_as_str(args[1]))
    res = -1 if a < b else (1 if a > b else 0)
    return TValue(val=res, sensitive=sens, refs=refs)


def fn_timestamp(_args: list[TValue], _ctx: EvalContext) -> TValue:
    return TValue(unknown=True)


def fn_plantimestamp(_args: list[TValue], ctx: EvalContext) -> TValue:
    if ctx.deterministic:
        return TValue(unknown=True)
    return TValue(val=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))


# --- Hash & Crypto functions ---


def _hash_fn(algo: str, *, b64: bool = False, is_file: bool = False) -> Callable[[list[TValue], EvalContext], TValue]:
    def _fn(args: list[TValue], ctx: EvalContext) -> TValue:
        if unk := _check_unknown(args):
            return unk
        sens, refs = _combine_meta(args, deep=False)
        data = _sandbox_path(_as_str(args[0]), ctx).read_bytes() if is_file else _as_str(args[0]).encode("utf-8")
        digest = hashlib.new(algo, data).digest()
        val = base64.b64encode(digest).decode("ascii") if b64 else digest.hex()
        return TValue(val=val, sensitive=sens, refs=refs)

    return _fn


def fn_uuid(_args: list[TValue], _ctx: EvalContext) -> TValue:
    return TValue(unknown=True)


def fn_uuidv5(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    ns_map = {
        "dns": uuid.NAMESPACE_DNS,
        "url": uuid.NAMESPACE_URL,
        "oid": uuid.NAMESPACE_OID,
        "x500": uuid.NAMESPACE_X500,
    }
    ns_raw = _as_str(args[0])
    ns = ns_map.get(ns_raw.lower()) or uuid.UUID(ns_raw)
    return TValue(val=str(uuid.uuid5(ns, _as_str(args[1]))), sensitive=sens, refs=refs)


# --- IP Network functions ---


def fn_cidrhost(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    net = ipaddress.ip_network(_as_str(args[0]), strict=False)
    hostnum = int(_as_num(args[1]))
    if hostnum < 0:
        addr = net.broadcast_address + hostnum + 1
    else:
        addr = net.network_address + hostnum
    return TValue(val=str(addr), sensitive=sens, refs=refs)


def fn_cidrnetmask(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    net = ipaddress.ip_network(_as_str(args[0]), strict=False)
    return TValue(val=str(net.netmask), sensitive=sens, refs=refs)


def fn_cidrsubnet(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    net = ipaddress.ip_network(_as_str(args[0]), strict=False)
    newbits = int(_as_num(args[1]))
    netnum = int(_as_num(args[2]))
    new_prefix = net.prefixlen + newbits
    if new_prefix > net.max_prefixlen or newbits < 0:
        raise FunctionError(f"cidrsubnet: invalid prefix {new_prefix}")
    if netnum < 0 or netnum >= (1 << newbits):
        raise FunctionError(f"cidrsubnet: netnum {netnum} out of range for {newbits} bits")
    step = 1 << (net.max_prefixlen - new_prefix)
    new_addr = ipaddress.ip_address(int(net.network_address) + netnum * step)
    sub = ipaddress.ip_network((new_addr, new_prefix), strict=True)
    return TValue(val=str(sub), sensitive=sens, refs=refs)


def fn_cidrsubnets(args: list[TValue], _ctx: EvalContext) -> TValue:
    if unk := _check_unknown(args):
        return unk
    sens, refs = _combine_meta(args, deep=False)
    net = ipaddress.ip_network(_as_str(args[0]), strict=False)
    cursor = int(net.network_address)
    end = int(net.broadcast_address) + 1
    out: list[TValue] = []
    for a in args[1:]:
        newbits = int(_as_num(a))
        new_prefix = net.prefixlen + newbits
        size = 1 << (net.max_prefixlen - new_prefix)
        # Align cursor up to size boundary
        rem = cursor % size
        if rem != 0:
            cursor += size - rem
        if cursor + size > end:
            raise FunctionError("cidrsubnets: not enough address space")
        sub = ipaddress.ip_network((ipaddress.ip_address(cursor), new_prefix), strict=True)
        out.append(TValue(val=str(sub), sensitive=sens, refs=refs))
        cursor += size
    return TValue(val=tuple(out), sensitive=sens, refs=refs)


# --- Type Conversion & Sensitivity functions ---


def fn_tobool(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].is_null:
        return args[0]
    return to_bool(args[0])


def fn_tonumber(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].is_null:
        return args[0]
    return to_number(args[0])


def fn_tostring(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].is_null:
        return args[0]
    return to_string(args[0])


def fn_tolist(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].unknown or args[0].is_null:
        return args[0]
    if args[0].is_list:
        return args[0]
    raise FunctionError(f"cannot convert {type(args[0].val).__name__} to list")


def fn_toset(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].unknown or args[0].is_null:
        return args[0]
    items = _as_list(args[0])
    dedup: list[TValue] = []
    for it in items:
        if it.unknown or not any(tvalue_equals(it, e).val for e in dedup):
            dedup.append(it)
    # OpenTofu sorts string sets lexicographically
    if all(i.is_string for i in dedup):
        dedup.sort(key=lambda x: str(x.val))
    elif all(i.is_number for i in dedup):
        dedup.sort(key=lambda x: float(x.val))
    return TValue(val=tuple(dedup), sensitive=args[0].sensitive, refs=args[0].refs)


def fn_tomap(args: list[TValue], _ctx: EvalContext) -> TValue:
    if args[0].unknown or args[0].is_null:
        return args[0]
    if args[0].is_map:
        return args[0]
    raise FunctionError(f"cannot convert {type(args[0].val).__name__} to map")


def fn_sensitive(args: list[TValue], _ctx: EvalContext) -> TValue:
    return args[0].mark_sensitive(True)


def fn_nonsensitive(args: list[TValue], _ctx: EvalContext) -> TValue:
    return args[0].mark_sensitive(False)


def fn_issensitive(args: list[TValue], _ctx: EvalContext) -> TValue:
    return TValue(val=args[0].sensitive, sensitive=False, refs=args[0].refs)


def fn_type(args: list[TValue], _ctx: EvalContext) -> TValue:
    v = args[0]
    if v.unknown:
        return TValue(val="dynamic")
    if v.is_null:
        return TValue(val="null")
    if v.is_bool:
        return TValue(val="bool")
    if v.is_number:
        return TValue(val="number")
    if v.is_string:
        return TValue(val="string")
    if v.is_list:
        return TValue(val="tuple")
    if v.is_map:
        return TValue(val="object")
    return TValue(val="any")


def fn_startswith_or_not(args: list[TValue], _ctx: EvalContext) -> TValue:
    return fn_startswith(args, _ctx)


def fn_plantimestamp_or_default(args: list[TValue], ctx: EvalContext) -> TValue:
    return fn_plantimestamp(args, ctx)


def fn_ephemeral_passthrough(args: list[TValue], _ctx: EvalContext) -> TValue:
    return args[0] if args else NULL_VAL


BUILTIN_FUNCTIONS: dict[str, Callable[[list[TValue], EvalContext], TValue]] = {
    # Numeric
    "abs": fn_abs,
    "ceil": fn_ceil,
    "floor": fn_floor,
    "log": fn_log,
    "max": fn_max,
    "min": fn_min,
    "parseint": fn_parseint,
    "pow": fn_pow,
    "signum": fn_signum,
    # String
    "chomp": fn_chomp,
    "endswith": fn_endswith,
    "format": fn_format,
    "formatlist": fn_formatlist,
    "indent": fn_indent,
    "join": fn_join,
    "lower": fn_lower,
    "regex": fn_regex,
    "regexall": fn_regexall,
    "replace": fn_replace,
    "split": fn_split,
    "startswith": fn_startswith,
    "strcontains": fn_strcontains,
    "strrev": fn_strrev,
    "substr": fn_substr,
    "templatestring": fn_templatestring,
    "title": fn_title,
    "trim": fn_trim,
    "trimprefix": fn_trimprefix,
    "trimspace": fn_trimspace,
    "trimsuffix": fn_trimsuffix,
    "upper": fn_upper,
    # Collection
    "alltrue": fn_alltrue,
    "anytrue": fn_anytrue,
    "chunklist": fn_chunklist,
    "coalesce": fn_coalesce,
    "coalescelist": fn_coalescelist,
    "compact": fn_compact,
    "concat": fn_concat,
    "contains": fn_contains,
    "distinct": fn_distinct,
    "element": fn_element,
    "flatten": fn_flatten,
    "index": fn_index,
    "keys": fn_keys,
    "length": fn_length,
    "lookup": fn_lookup,
    "matchkeys": fn_matchkeys,
    "merge": fn_merge,
    "one": fn_one,
    "range": fn_range,
    "reverse": fn_reverse,
    "setintersection": fn_setintersection,
    "setproduct": fn_setproduct,
    "setsubtract": fn_setsubtract,
    "setunion": fn_setunion,
    "slice": fn_slice,
    "sort": fn_sort,
    "sum": fn_sum,
    "transpose": fn_transpose,
    "values": fn_values,
    "zipmap": fn_zipmap,
    # Encoding
    "base64decode": fn_base64decode,
    "base64encode": fn_base64encode,
    "base64gzip": fn_base64gzip,
    "csvdecode": fn_csvdecode,
    "jsondecode": fn_jsondecode,
    "jsonencode": fn_jsonencode,
    "textdecodebase64": fn_textdecodebase64,
    "textencodebase64": fn_textencodebase64,
    "urldecode": fn_urldecode,
    "urlencode": fn_urlencode,
    "yamldecode": fn_yamldecode,
    "yamlencode": fn_yamlencode,
    # Filesystem
    "abspath": fn_abspath,
    "basename": fn_basename,
    "dirname": fn_dirname,
    "file": fn_file,
    "filebase64": fn_filebase64,
    "fileexists": fn_fileexists,
    "fileset": fn_fileset,
    "pathexpand": fn_pathexpand,
    "templatefile": fn_templatefile,
    # Date/time
    "formatdate": fn_formatdate,
    "plantimestamp": fn_plantimestamp,
    "timeadd": fn_timeadd,
    "timecmp": fn_timecmp,
    "timestamp": fn_timestamp,
    # Hash & crypto
    "base64sha256": _hash_fn("sha256", b64=True),
    "base64sha512": _hash_fn("sha512", b64=True),
    "filebase64sha256": _hash_fn("sha256", b64=True, is_file=True),
    "filebase64sha512": _hash_fn("sha512", b64=True, is_file=True),
    "filemd5": _hash_fn("md5", is_file=True),
    "filesha1": _hash_fn("sha1", is_file=True),
    "filesha256": _hash_fn("sha256", is_file=True),
    "filesha512": _hash_fn("sha512", is_file=True),
    "md5": _hash_fn("md5"),
    "sha1": _hash_fn("sha1"),
    "sha256": _hash_fn("sha256"),
    "sha512": _hash_fn("sha512"),
    "uuid": fn_uuid,
    "uuidv5": fn_uuidv5,
    # IP network
    "cidrhost": fn_cidrhost,
    "cidrnetmask": fn_cidrnetmask,
    "cidrsubnet": fn_cidrsubnet,
    "cidrsubnets": fn_cidrsubnets,
    # Type & sensitivity
    "issensitive": fn_issensitive,
    "nonsensitive": fn_nonsensitive,
    "sensitive": fn_sensitive,
    "tobool": fn_tobool,
    "tolist": fn_tolist,
    "tomap": fn_tomap,
    "tonumber": fn_tonumber,
    "toset": fn_toset,
    "tostring": fn_tostring,
    "type": fn_type,
}
