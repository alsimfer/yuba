"""Demand-driven OpenTofu/Terraform static HCL evaluator.

Supports:
- Full HCL2 expressions, 130+ OpenTofu functions, templates, directives, splats, for-expressions
- Unknown & sensitivity propagation with strict output scrubbing
- Demand-driven per-value memoization (resolves cross-module cycles like real OpenTofu)
- Module / resource / data / nested dynamic block expansion (count, for_each, lifecycle.enabled)
- Exact value-flow edges AND static ordering edges
- Full metadata (comments, provider, region, tags + default_tags, lifecycle, provisioners, moved)
- Variables / locals / outputs with downstream consumer tracking
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yuba.ast_nodes import (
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
    SplatExpr,
    TemplateExpr,
    TemplateForExpr,
    TemplateIfExpr,
    TupleExpr,
    UnaryExpr,
    VarExpr,
)
from yuba.functions import BUILTIN_FUNCTIONS, EvalContext, FunctionError
from yuba.hcl_parser import parse_expr_string, parse_template_string
from yuba.loader import (
    ModuleConfig,
    load_module_dir,
    load_supply_values,
    load_tfvars_files,
)
from yuba.redact import Redactor, secret_attrs
from yuba.remote import CACHE_DIR, ResolvedModule, resolve_module_source
from yuba.values import (
    NULL_VAL,
    TValue,
    normalize_number,
    to_bool,
    to_number,
    to_string,
    tvalue_equals,
)


class EvalError(Exception):
    """Raised during expression evaluation (caught by try()/can() or recorded as diagnostic)."""


def _format_index_key(key: int | str) -> str:
    if isinstance(key, int):
        return f"[{key}]"
    return f"[{json.dumps(key)}]"


def _module_read_roots(mod_dir: Path) -> tuple[Path, ...]:
    """A module may read files in its own directory and, when fetched, anywhere in its downloaded package."""
    resolved = mod_dir.resolve()
    roots = [resolved]
    cache = CACHE_DIR.resolve()
    if resolved.is_relative_to(cache):
        parts = resolved.relative_to(cache).parts
        if len(parts) >= 2:
            roots.append(cache / parts[0] / parts[1])
    return tuple(roots)


def _plain_tags(tv: TValue) -> dict[str, str]:
    """Known, non-sensitive tag values as strings. A sensitive tag map hides every tag (marks sit on the container)."""
    if tv.sensitive or not tv.is_map:
        return {}
    out: dict[str, str] = {}
    for tk, tval in tv.val.items():
        if not tval.unknown and not tval.has_sensitive() and tval.val is not None and not tval.is_list and not tval.is_map:
            out[str(tk)] = str(to_string(tval).val)
    return out


def _is_resource_or_data_ref(ref: str) -> bool:
    """Distinguish resource/data instance refs from var/local/output provenance tokens."""
    if ref.startswith(("var:", "local:", "output:")):
        return False
    return True


def _extract_static_refs(expr: Expr | None) -> list[tuple[str, ...]]:
    """Extract static AST reference chains for ordering edges (e.g. ('aws_vpc', 'main'), ('module', 'net', 'vpc_id')), sorted."""
    if expr is None:
        return []
    refs: set[tuple[str, ...]] = set()

    def _chain(e: Expr) -> list[str] | None:
        if isinstance(e, VarExpr):
            return [e.name]
        if isinstance(e, GetAttrExpr):
            base = _chain(e.base)
            if base is not None:
                return [*base, e.attr]
        if isinstance(e, IndexExpr):
            return _chain(e.base)
        if isinstance(e, SplatExpr):
            return _chain(e.base)
        return None

    def _walk(e: Expr) -> None:
        ch = _chain(e)
        if ch is not None:
            if len(ch) >= 2:
                refs.add(tuple(ch))
            if isinstance(e, IndexExpr):
                _walk(e.index)
            return
        if isinstance(e, (LiteralExpr, VarExpr)):
            return
        if isinstance(e, GetAttrExpr):
            _walk(e.base)
        elif isinstance(e, IndexExpr):
            _walk(e.base)
            _walk(e.index)
        elif isinstance(e, SplatExpr):
            _walk(e.base)
        elif isinstance(e, UnaryExpr):
            _walk(e.operand)
        elif isinstance(e, BinaryExpr):
            _walk(e.left)
            _walk(e.right)
        elif isinstance(e, ConditionalExpr):
            _walk(e.cond)
            _walk(e.true_expr)
            _walk(e.false_expr)
        elif isinstance(e, CallExpr):
            for a in e.args:
                _walk(a)
        elif isinstance(e, TupleExpr):
            for it in e.items:
                _walk(it)
        elif isinstance(e, ObjectExpr):
            for item in e.items:
                if item.raw_ident_key is None:
                    _walk(item.key)
                _walk(item.value)
        elif isinstance(e, ForExpr):
            _walk(e.coll)
            if e.key_expr:
                _walk(e.key_expr)
            _walk(e.val_expr)
            if e.cond_expr:
                _walk(e.cond_expr)
        elif isinstance(e, TemplateExpr):
            for p in e.parts:
                _walk(p)
        elif isinstance(e, TemplateIfExpr):
            _walk(e.cond)
            for p in e.true_parts:
                _walk(p)
            for p in e.false_parts:
                _walk(p)
        elif isinstance(e, TemplateForExpr):
            _walk(e.coll)
            for p in e.body_parts:
                _walk(p)

    _walk(expr)
    return sorted(refs)


def _unwrap_splat_chain(expr: Expr) -> tuple[SplatExpr, list[tuple[str, Any]]] | None:
    """If expr is a chain of GetAttrExpr / IndexExpr ending in SplatExpr, return (splat, ops)."""
    ops: list[tuple[str, Any]] = []
    cur: Expr = expr
    while isinstance(cur, (GetAttrExpr, IndexExpr)):
        if isinstance(cur, GetAttrExpr):
            ops.append(("attr", cur.attr))
            cur = cur.base
        else:
            ops.append(("index", cur.index))
            cur = cur.base
    if isinstance(cur, SplatExpr):
        ops.reverse()
        return cur, ops
    return None


@dataclass
class EvaluatedInstance:
    """A single evaluated resource or data source instance."""

    address: str
    mode: str  # "managed" | "data"
    resource_type: str
    name: str
    module_path: str  # "" for root, "module.net" or 'module.svc["a"]' for child
    index_key: int | str | None
    attributes: dict[str, TValue]
    nested_blocks: dict[str, list[dict[str, TValue]]]
    file: str
    line: int
    end_line: int
    comment: str = ""
    provider: str = ""
    provider_alias: str = ""
    region: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    lifecycle: dict[str, Any] = field(default_factory=dict)
    provisioners: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    unknown_count: bool = False
    value_flow_attrs: dict[str, set[str]] = field(default_factory=dict)  # upstream_addr -> set of attr names
    ordering_refs: set[str] = field(default_factory=set)
    var_refs: set[str] = field(default_factory=set)
    local_refs: set[str] = field(default_factory=set)

    def as_tvalue(self) -> TValue:
        """Convert this instance into an object TValue carrying its own address as ref."""
        obj: dict[str, TValue] = {}
        for k, v in self.attributes.items():
            obj[k] = v.with_refs(frozenset({self.address}))
        for btype, blist in self.nested_blocks.items():
            obj[btype] = TValue(
                val=tuple(
                    TValue(
                        val={k: v.with_refs(frozenset({self.address})) for k, v in b.items()},
                        refs=frozenset({self.address}),
                        unknown_ref=(self.address, f"{btype}[{i}]"),
                    )
                    for i, b in enumerate(blist)
                ),
                refs=frozenset({self.address}),
            )
        # terraform_data: output equals input (if provided), else null
        if self.resource_type == "terraform_data" and "output" not in obj:
            if "input" in obj:
                obj["output"] = obj["input"].with_refs(frozenset({self.address}))
            else:
                obj["output"] = TValue(val=None, refs=frozenset({self.address}))
        return TValue(
            val=obj,
            refs=frozenset({self.address}),
            unknown_ref=(self.address, ""),
        )


@dataclass
class ModuleNode:
    """Metadata about an evaluated (or placeholder) module instance."""

    path: str  # "" for root, "module.net", 'module.svc["a"]'
    name: str
    parent_path: str
    source: str
    source_kind: str
    version: str = ""
    ref: str = ""
    commit: str = ""
    is_placeholder: bool = False
    error: str = ""
    comment: str = ""
    file: str = ""
    line: int = 1
    variables: list[dict[str, Any]] = field(default_factory=list)
    locals: list[dict[str, Any]] = field(default_factory=list)
    outputs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class EvaluationResult:
    """Full output of static evaluation for a Terraform/OpenTofu root module."""

    root_dir: Path
    instances: dict[str, EvaluatedInstance]
    modules: dict[str, ModuleNode]
    root_outputs: dict[str, TValue]
    value_flow_edges: list[dict[str, Any]]
    ordering_edges: list[dict[str, Any]]
    moved: list[dict[str, str]]
    diagnostics: list[Diagnostic]
    providers: dict[str, dict[str, Any]]
    redactor: Redactor = field(default_factory=Redactor)
    deterministic: bool = False


def type_secret_attrs(inst: EvaluatedInstance) -> frozenset[str]:
    """Attributes of `inst` that are secret because of its resource type (e.g. an SSM SecureString `value`)."""
    known = {k: tv.val for k in ("type", "name") if (tv := inst.attributes.get(k)) is not None and tv.is_string and not tv.sensitive}
    return secret_attrs(inst.resource_type, known, inst.name)


@dataclass
class _ProviderInfo:
    name: str
    alias: str
    region: str
    default_tags: dict[str, str]


class _ModuleInstance:
    """Lazy, demand-driven evaluator for a single module instantiation."""

    def __init__(
        self,
        *,
        evaluator: Evaluator,
        path: str,
        name: str,
        parent: _ModuleInstance | None,
        config: ModuleConfig | None,
        resolved: ResolvedModule,
        var_bindings: dict[str, tuple[_ModuleInstance | None, Expr | None, TValue | None, str]],
        provider_map: dict[str, str],  # child provider key -> parent provider key
        call_comment: str = "",
        call_file: str = "",
        call_line: int = 1,
        call_depends_on: list[str] | None = None,
    ) -> None:
        self.ev = evaluator
        self.path = path
        self.name = name
        self.parent = parent
        self.config = config
        self.resolved = resolved
        # var_name -> (caller_mod, expr, precomputed_tval, origin)
        self.var_bindings = var_bindings
        self.provider_map = provider_map
        self.call_comment = call_comment
        self.call_file = call_file
        self.call_line = call_line
        self.call_depends_on = call_depends_on or []

        # Memoization caches
        self._var_cache: dict[str, TValue] = {}
        self._var_origin: dict[str, str] = {}
        self._local_cache: dict[str, TValue] = {}
        self._output_cache: dict[str, TValue] = {}
        self._resource_cache: dict[tuple[str, str, str], TValue] = {}  # (mode, type, name) -> TValue
        self._child_modules_cache: dict[str, tuple[list[_ModuleInstance], str]] = {}  # name -> (instances, mode)
        self._providers: dict[str, _ProviderInfo] = {}
        self._providers_loaded = False
        self._active: set[str] = set()

    @property
    def prefix(self) -> str:
        return f"{self.path}." if self.path else ""

    def eval_ctx(self) -> EvalContext:
        mod_dir = self.config.directory if self.config else self.ev.root_dir

        def _render_tpl(tpl_str: str, vars_map: dict[str, TValue], filename: str) -> TValue:
            expr = parse_template_string(tpl_str, filename)
            return self.eval_expr(expr, local_scope=vars_map)

        return EvalContext(
            module_dir=mod_dir,
            root_dir=self.ev.root_dir,
            render_template=_render_tpl,
            extra_roots=_module_read_roots(mod_dir),
            deterministic=self.ev.deterministic,
        )

    def _ensure_providers(self) -> None:
        if self._providers_loaded or self.config is None:
            self._providers_loaded = True
            return
        self._providers_loaded = True
        # Inherit default providers from parent
        if self.parent is not None:
            self.parent._ensure_providers()
            for k, pinfo in self.parent._providers.items():
                if "." not in k:
                    self._providers[k] = pinfo
            for child_key, parent_key in self.provider_map.items():
                if parent_key in self.parent._providers:
                    self._providers[child_key] = self.parent._providers[parent_key]
        # Load local provider blocks
        for pblock in self.config.providers:
            if not pblock.labels:
                continue
            pname = pblock.labels[0]
            alias = ""
            if "alias" in pblock.attributes:
                av = self.eval_expr(pblock.attributes["alias"].expr)
                if av.is_string:
                    alias = str(av.val)
            region = ""
            if "region" in pblock.attributes:
                rv = self.eval_expr(pblock.attributes["region"].expr)
                if rv.is_string:
                    region = str(rv.val)
            dtags: dict[str, str] = {}
            for nb in pblock.blocks:
                if nb.type == "default_tags" and "tags" in nb.attributes:
                    dtags.update(_plain_tags(self.eval_expr(nb.attributes["tags"].expr)))
            pkey = f"{pname}.{alias}" if alias else pname
            self._providers[pkey] = _ProviderInfo(
                name=pname,
                alias=alias,
                region=region,
                default_tags=dtags,
            )

    def resolve_provider_for_block(self, block: Block, rtype: str) -> tuple[str, str, str, dict[str, str]]:
        self._ensure_providers()
        if "provider" in block.attributes:
            raw_p = block.attributes["provider"].raw.strip()
            if raw_p in self._providers:
                pi = self._providers[raw_p]
                return pi.name, pi.alias, pi.region, dict(pi.default_tags)
            parts = raw_p.split(".", 1)
            return parts[0], (parts[1] if len(parts) > 1 else ""), "", {}
        default_pname = rtype.split("_", 1)[0] if "_" in rtype else rtype
        if default_pname in self._providers:
            pi = self._providers[default_pname]
            return pi.name, pi.alias, pi.region, dict(pi.default_tags)
        return default_pname, "", "", {}

    def get_var(self, name: str) -> TValue:
        if name in self._var_cache:
            return self._var_cache[name]
        guard = f"var:{name}"
        if guard in self._active:
            return TValue(unknown=True)
        self._active.add(guard)
        try:
            var_token = f"var:{self.prefix}{name}"
            decl = self.config.variables.get(name) if self.config else None
            is_sensitive = False
            if decl and "sensitive" in decl.attributes:
                sv = self.eval_expr(decl.attributes["sensitive"].expr)
                if sv.is_bool and sv.val:
                    is_sensitive = True

            val: TValue | None = None
            origin = "unset"

            # 1. Explicit binding (tfvars / -var / parent module call)
            if name in self.var_bindings:
                caller, expr, pre_tv, orig = self.var_bindings[name]
                origin = orig
                if pre_tv is not None:
                    val = pre_tv
                elif expr is not None:
                    val = caller.eval_expr(expr) if caller is not None else self.eval_expr(expr)

            # 2. Supply file override for unset root vars
            if val is None and self.path == "" and f"var.{name}" in self.ev.supply_values:
                val = self.ev.supply_values[f"var.{name}"]
                origin = "yuba.values.json"

            # 3. Default in variable block
            if val is None and decl is not None and "default" in decl.attributes:
                val = self.eval_expr(decl.attributes["default"].expr)
                origin = "default"

            # 4. Unset variable -> unknown placeholder
            if val is None:
                val = TValue(unknown=True, unknown_ref=(f"{self.prefix}var.{name}", ""))
                origin = "unset"

            # 5. Apply declared variable `type` constraint (including optional(T, default))
            if decl is not None and "type" in decl.attributes and not val.unknown:
                try:
                    val = self._coerce_to_type(val, decl.attributes["type"].expr)
                except Exception:
                    pass

            val = val.with_refs(frozenset({var_token}))
            if is_sensitive:
                val = val.mark_sensitive(True)
            self._var_cache[name] = val
            self._var_origin[name] = origin
            return val
        finally:
            self._active.discard(guard)

    def _coerce_to_type(self, tv: TValue, type_expr: Expr) -> TValue:
        """Apply OpenTofu variable type constraint coercion including optional(T, default)."""
        if tv.unknown or tv.is_null:
            return tv
        if isinstance(type_expr, VarExpr):
            tname = type_expr.name
            if tname == "string":
                return to_string(tv)
            if tname == "number":
                return to_number(tv)
            if tname == "bool":
                return to_bool(tv)
            return tv
        if isinstance(type_expr, CallExpr):
            cname = type_expr.name
            if cname == "optional" and type_expr.args:
                return self._coerce_to_type(tv, type_expr.args[0])
            if cname in ("list", "set") and type_expr.args and tv.is_list:
                elem_t = type_expr.args[0]
                coerced = tuple(self._coerce_to_type(it, elem_t) for it in tv.val)
                return TValue(val=coerced, sensitive=tv.sensitive, refs=tv.refs, unknown_ref=tv.unknown_ref)
            if cname == "map" and type_expr.args and tv.is_map:
                elem_t = type_expr.args[0]
                coerced_m = {k: self._coerce_to_type(v, elem_t) for k, v in tv.val.items()}
                return TValue(val=coerced_m, sensitive=tv.sensitive, refs=tv.refs, unknown_ref=tv.unknown_ref)
            if cname == "tuple" and type_expr.args and isinstance(type_expr.args[0], TupleExpr) and tv.is_list:
                elem_types = type_expr.args[0].items
                coerced_t = tuple(
                    self._coerce_to_type(it, elem_types[i]) if i < len(elem_types) else it
                    for i, it in enumerate(tv.val)
                )
                return TValue(val=coerced_t, sensitive=tv.sensitive, refs=tv.refs, unknown_ref=tv.unknown_ref)
            if cname == "object" and type_expr.args and isinstance(type_expr.args[0], ObjectExpr) and tv.is_map:
                schema_obj = type_expr.args[0]
                out_map: dict[str, TValue] = dict(tv.val)
                for item in schema_obj.items:
                    key = item.raw_ident_key
                    if key is None and isinstance(item.key, LiteralExpr):
                        key = str(item.key.value)
                    if not key:
                        continue
                    field_type = item.value
                    if key in out_map and not out_map[key].is_null:
                        out_map[key] = self._coerce_to_type(out_map[key], field_type)
                    elif isinstance(field_type, CallExpr) and field_type.name == "optional":
                        if len(field_type.args) >= 2:
                            def_val = self.eval_expr(field_type.args[1])
                            out_map[key] = self._coerce_to_type(def_val, field_type.args[0])
                        else:
                            out_map.setdefault(key, NULL_VAL)
                return TValue(val=out_map, sensitive=tv.sensitive, refs=tv.refs, unknown_ref=tv.unknown_ref)
        return tv

    def get_local(self, name: str) -> TValue:
        if name in self._local_cache:
            return self._local_cache[name]
        if self.config is None or name not in self.config.locals:
            raise EvalError(f"undefined local.{name} in {self.path or 'root'}")
        guard = f"local:{name}"
        if guard in self._active:
            self.ev.diagnostics.append(
                Diagnostic("warning", f"cyclic local reference local.{name}", self.config.locals[name].span.file, self.config.locals[name].span.line)
            )
            return TValue(unknown=True)
        self._active.add(guard)
        try:
            local_token = f"local:{self.prefix}{name}"
            val = self.eval_expr(self.config.locals[name].expr).with_refs(frozenset({local_token}))
            self._local_cache[name] = val
            return val
        finally:
            self._active.discard(guard)

    def get_output(self, name: str) -> TValue:
        if name in self._output_cache:
            return self._output_cache[name]
        if self.config is None or name not in self.config.outputs:
            if self.resolved.is_placeholder:
                addr = f"{self.path}.output.{name}" if self.path else f"output.{name}"
                return TValue(unknown=True, unknown_ref=(addr, ""))
            raise EvalError(f"undefined output {name!r} in module {self.path or 'root'}")
        guard = f"output:{name}"
        if guard in self._active:
            return TValue(unknown=True)
        self._active.add(guard)
        try:
            oblock = self.config.outputs[name]
            val = self.eval_expr(oblock.attributes["value"].expr) if "value" in oblock.attributes else NULL_VAL
            if "sensitive" in oblock.attributes:
                sv = self.eval_expr(oblock.attributes["sensitive"].expr)
                if sv.is_bool and sv.val:
                    val = val.mark_sensitive(True)
            self._output_cache[name] = val
            return val
        finally:
            self._active.discard(guard)

    def _is_block_enabled(self, block: Block, local_scope: dict[str, TValue] | None = None) -> bool:
        for nb in block.blocks:
            if nb.type == "lifecycle" and "enabled" in nb.attributes:
                ev = self.eval_expr(nb.attributes["enabled"].expr, local_scope=local_scope)
                if ev.is_bool and not ev.val:
                    return False
        return True

    def get_resource_or_data(self, mode: str, rtype: str, rname: str) -> TValue:
        cache_key = (mode, rtype, rname)
        if cache_key in self._resource_cache:
            return self._resource_cache[cache_key]
        if self.config is None:
            raise EvalError(f"no config for module {self.path}")
        blocks = self.config.resources if mode == "managed" else self.config.data_sources
        block = blocks.get((rtype, rname))
        if block is None:
            raise EvalError(f"undefined {mode} {rtype}.{rname} in {self.path or 'root'}")

        guard = f"{mode}:{rtype}.{rname}"
        if guard in self._active:
            return TValue(unknown=True)
        self._active.add(guard)
        try:
            result = self._expand_resource_block(mode, rtype, rname, block)
            self._resource_cache[cache_key] = result
            return result
        finally:
            self._active.discard(guard)

    def _expand_resource_block(self, mode: str, rtype: str, rname: str, block: Block) -> TValue:
        addr_base = f"{self.prefix}data.{rtype}.{rname}" if mode == "data" else f"{self.prefix}{rtype}.{rname}"

        # Check lifecycle.enabled
        if not self._is_block_enabled(block):
            if "count" in block.attributes:
                return TValue(val=())
            if "for_each" in block.attributes:
                return TValue(val={})
            return NULL_VAL

        if "count" in block.attributes:
            cv = self.eval_expr(block.attributes["count"].expr)
            meta_refs = cv.all_refs()
            if cv.unknown:
                inst = self._eval_single_instance(
                    mode=mode,
                    rtype=rtype,
                    rname=rname,
                    block=block,
                    address=f"{addr_base}[0]",
                    index_key=0,
                    local_scope={"count": TValue(val={"index": TValue(val=0)})},
                    extra_meta_refs=meta_refs,
                    unknown_count=True,
                )
                return TValue(val=(inst.as_tvalue(),), refs=meta_refs)
            n = int(to_number(cv).val)
            items: list[TValue] = []
            for idx in range(max(0, n)):
                scope = {"count": TValue(val={"index": TValue(val=idx)})}
                inst = self._eval_single_instance(
                    mode=mode,
                    rtype=rtype,
                    rname=rname,
                    block=block,
                    address=f"{addr_base}[{idx}]",
                    index_key=idx,
                    local_scope=scope,
                    extra_meta_refs=meta_refs,
                )
                items.append(inst.as_tvalue())
            return TValue(val=tuple(items), refs=meta_refs)

        if "for_each" in block.attributes:
            fv = self.eval_expr(block.attributes["for_each"].expr)
            meta_refs = fv.all_refs()
            sensitive_keys = fv.sensitive or (fv.is_list and any(it.sensitive for it in fv.val))
            if sensitive_keys:
                # OpenTofu refuses sensitive for_each; instance keys would put the secret into every address.
                self.ev.diagnostics.append(
                    Diagnostic(
                        "error",
                        f"{addr_base}: for_each uses a sensitive value; instance keys are hidden",
                        self._rel_file(block.span.file),
                        block.span.line,
                    )
                )
            if fv.unknown or sensitive_keys:
                inst = self._eval_single_instance(
                    mode=mode,
                    rtype=rtype,
                    rname=rname,
                    block=block,
                    address=f'{addr_base}["*"]',
                    index_key="*",
                    local_scope={
                        "each": TValue(
                            val={
                                "key": TValue(unknown=True, sensitive=sensitive_keys),
                                "value": TValue(unknown=True, sensitive=sensitive_keys),
                            }
                        )
                    },
                    extra_meta_refs=meta_refs,
                    unknown_count=True,
                )
                return TValue(val={"*": inst.as_tvalue()}, refs=meta_refs)
            out_map: dict[str, TValue] = {}
            entries: list[tuple[str, TValue]] = []
            if fv.is_map:
                for k in sorted(fv.val.keys()):
                    entries.append((str(k), fv.val[k]))
            elif fv.is_list:
                for it in fv.val:
                    ks = str(to_string(it).val) if not it.unknown else "*"
                    entries.append((ks, it))
            for k_str, v_tv in entries:
                scope = {
                    "each": TValue(
                        val={
                            "key": TValue(val=k_str, sensitive=fv.sensitive, refs=fv.refs),
                            "value": v_tv,
                        }
                    )
                }
                inst = self._eval_single_instance(
                    mode=mode,
                    rtype=rtype,
                    rname=rname,
                    block=block,
                    address=f"{addr_base}{_format_index_key(k_str)}",
                    index_key=k_str,
                    local_scope=scope,
                    extra_meta_refs=meta_refs,
                )
                out_map[k_str] = inst.as_tvalue()
            return TValue(val=out_map, refs=meta_refs)

        inst = self._eval_single_instance(
            mode=mode,
            rtype=rtype,
            rname=rname,
            block=block,
            address=addr_base,
            index_key=None,
            local_scope={},
            extra_meta_refs=frozenset(),
        )
        return inst.as_tvalue()

    def _eval_nested_blocks(
        self,
        blocks: list[Block],
        local_scope: dict[str, TValue],
        vf_attrs: dict[str, set[str]],
        var_refs: set[str],
        local_refs: set[str],
    ) -> dict[str, list[dict[str, TValue]]]:
        result: dict[str, list[dict[str, TValue]]] = {}

        def _eval_body(b: Block, scope: dict[str, TValue], parent_btype: str) -> dict[str, TValue]:
            obj: dict[str, TValue] = {}
            for aname, attr in b.attributes.items():
                tv = self.eval_expr(attr.expr, local_scope=scope)
                obj[aname] = tv
                self._record_refs(tv, f"{parent_btype}.{aname}", vf_attrs, var_refs, local_refs)
            if b.blocks:
                sub = self._eval_nested_blocks(b.blocks, scope, vf_attrs, var_refs, local_refs)
                for st, slist in sub.items():
                    obj[st] = TValue(val=tuple(TValue(val=s) for s in slist))
            return obj

        for nb in blocks:
            if nb.type in ("lifecycle", "provisioner", "connection"):
                continue
            if nb.type == "dynamic" and nb.labels:
                target_type = nb.labels[0]
                fe_attr = nb.attributes.get("for_each")
                iter_name = target_type
                if "iterator" in nb.attributes:
                    iter_name = nb.attributes["iterator"].raw.strip().strip('"')
                content_block = next((c for c in nb.blocks if c.type == "content"), None)
                if fe_attr is None or content_block is None:
                    continue
                fv = self.eval_expr(fe_attr.expr, local_scope=local_scope)
                self._record_refs(fv, f"dynamic.{target_type}", vf_attrs, var_refs, local_refs)
                if fv.unknown:
                    continue
                entries: list[tuple[Any, TValue]] = []
                if fv.is_map:
                    entries = [(k, fv.val[k]) for k in sorted(fv.val.keys())]
                elif fv.is_list:
                    entries = [(i, it) for i, it in enumerate(fv.val)]
                for k, v in entries:
                    child_scope = dict(local_scope)
                    child_scope[iter_name] = TValue(
                        val={
                            "key": TValue(val=k, sensitive=fv.sensitive, refs=fv.refs),
                            "value": v.mark_sensitive(True) if fv.sensitive else v,
                        }
                    )
                    result.setdefault(target_type, []).append(_eval_body(content_block, child_scope, target_type))
            else:
                result.setdefault(nb.type, []).append(_eval_body(nb, local_scope, nb.type))
        return result

    def _record_refs(
        self,
        tv: TValue,
        attr_name: str,
        vf_attrs: dict[str, set[str]],
        var_refs: set[str],
        local_refs: set[str],
    ) -> None:
        for r in tv.all_refs():
            if r.startswith("var:"):
                var_refs.add(r[4:])
            elif r.startswith("local:"):
                local_refs.add(r[6:])
            elif _is_resource_or_data_ref(r):
                vf_attrs.setdefault(r, set()).add(attr_name)

    def _eval_single_instance(
        self,
        *,
        mode: str,
        rtype: str,
        rname: str,
        block: Block,
        address: str,
        index_key: int | str | None,
        local_scope: dict[str, TValue],
        extra_meta_refs: frozenset[str],
        unknown_count: bool = False,
    ) -> EvaluatedInstance:
        attrs: dict[str, TValue] = {}
        vf_attrs: dict[str, set[str]] = {}
        var_refs: set[str] = set()
        local_refs: set[str] = set()
        ordering_refs: set[str] = set()
        depends_on_list: list[str] = []

        for r in extra_meta_refs:
            if r.startswith("var:"):
                var_refs.add(r[4:])
            elif r.startswith("local:"):
                local_refs.add(r[6:])
            elif _is_resource_or_data_ref(r):
                vf_attrs.setdefault(r, set()).add("count/for_each")

        # Evaluate attributes (skip meta-arguments)
        for aname, attr in block.attributes.items():
            # Collect static AST references for ordering graph
            for chain in _extract_static_refs(attr.expr):
                self._resolve_static_chain_to_ordering(chain, ordering_refs)

            if aname in ("count", "for_each", "provider"):
                continue
            if aname == "depends_on":
                if isinstance(attr.expr, TupleExpr):
                    for dep_e in attr.expr.items:
                        for chain in _extract_static_refs(dep_e):
                            self._resolve_static_chain_to_ordering(chain, ordering_refs)
                            depends_on_list.append(".".join(chain))
                continue
            try:
                tv = self.eval_expr(attr.expr, local_scope=local_scope)
            except Exception as exc:
                self.ev.diagnostics.append(
                    Diagnostic("warning", f"{address}.{aname}: {exc}", attr.span.file, attr.span.line)
                )
                tv = TValue(unknown=True)
            attrs[aname] = tv
            self._record_refs(tv, aname, vf_attrs, var_refs, local_refs)

        # Evaluate nested blocks (including dynamic)
        nested = self._eval_nested_blocks(block.blocks, local_scope, vf_attrs, var_refs, local_refs)
        for nb in block.blocks:
            for attr in nb.attributes.values():
                for chain in _extract_static_refs(attr.expr):
                    self._resolve_static_chain_to_ordering(chain, ordering_refs)

        # Lifecycle & provisioners metadata
        lifecycle_meta: dict[str, Any] = {}
        provisioners: list[str] = []
        for nb in block.blocks:
            if nb.type == "lifecycle":
                for lk, lattr in nb.attributes.items():
                    if lk == "ignore_changes":
                        lifecycle_meta[lk] = lattr.raw.strip()
                    else:
                        try:
                            lifecycle_meta[lk] = self.eval_expr(lattr.expr, local_scope=local_scope).to_raw()
                        except Exception:
                            lifecycle_meta[lk] = lattr.raw.strip()
            elif nb.type == "provisioner" and nb.labels:
                provisioners.append(nb.labels[0])

        # Provider, region, and merged tags (default_tags + resource tags)
        pname, palias, region, default_tags = self.resolve_provider_for_block(block, rtype)
        merged_tags = dict(default_tags)
        if "tags" in attrs and attrs["tags"].is_map:
            merged_tags.update(_plain_tags(attrs["tags"]))
        elif "tags_all" in attrs and attrs["tags_all"].is_map:
            merged_tags.update(_plain_tags(attrs["tags_all"]))

        # Include module-level depends_on
        for dep in self.call_depends_on:
            ordering_refs.add(dep)

        # Remove self-reference if any
        vf_attrs.pop(address, None)
        ordering_refs.discard(address)

        rel_file = self._rel_file(block.span.file)
        inst = EvaluatedInstance(
            address=address,
            mode=mode,
            resource_type=rtype,
            name=rname,
            module_path=self.path,
            index_key=index_key,
            attributes=attrs,
            nested_blocks=nested,
            file=rel_file,
            line=block.span.line,
            end_line=block.span.end_line,
            comment=block.comment,
            provider=pname,
            provider_alias=palias,
            region=region,
            tags=merged_tags,
            lifecycle=lifecycle_meta,
            provisioners=provisioners,
            depends_on=depends_on_list,
            unknown_count=unknown_count,
            value_flow_attrs=vf_attrs,
            ordering_refs=ordering_refs,
            var_refs=var_refs,
            local_refs=local_refs,
        )
        self.ev.instances[address] = inst
        return inst

    def _resolve_static_chain_to_ordering(self, chain: tuple[str, ...], out: set[str]) -> None:
        if not chain or self.config is None:
            return
        head = chain[0]
        if head in ("var", "local", "each", "count", "path", "terraform", "self"):
            return
        if head == "data" and len(chain) >= 3:
            out.add(f"{self.prefix}data.{chain[1]}.{chain[2]}")
        elif head == "module" and len(chain) >= 2:
            out.add(f"{self.prefix}module.{chain[1]}")
        elif len(chain) >= 2 and (head, chain[1]) in self.config.resources:
            out.add(f"{self.prefix}{head}.{chain[1]}")

    def expand_child_module(self, mname: str) -> tuple[list[_ModuleInstance], str]:
        """Expand a child `module "<mname>"` call lazily; returns (instances, mode)."""
        if mname in self._child_modules_cache:
            return self._child_modules_cache[mname]
        if self.config is None or mname not in self.config.modules:
            raise EvalError(f"undefined module.{mname} in {self.path or 'root'}")

        block = self.config.modules[mname]
        if not self._is_block_enabled(block):
            res: tuple[list[_ModuleInstance], str] = ([], "disabled")
            self._child_modules_cache[mname] = res
            return res

        # Resolve source & version
        source_attr = block.attributes.get("source")
        source_str = ""
        if source_attr:
            sv = self.eval_expr(source_attr.expr)
            source_str = str(sv.val) if sv.is_string else source_attr.raw.strip().strip('"')
        version_str = ""
        if "version" in block.attributes:
            vv = self.eval_expr(block.attributes["version"].expr)
            version_str = str(vv.val) if vv.is_string else block.attributes["version"].raw.strip().strip('"')

        # Compute .terraform/modules key (e.g. "network" or "parent.child")
        tf_mod_key = ".".join(
            p.split("[", 1)[0]
            for p in ([*self.path.split("."), f"module.{mname}"] if self.path else [f"module.{mname}"])
            if p != "module"
        )
        # Simpler: strip leading "module." segments
        mod_key_parts = [seg[7:].split("[", 1)[0] for seg in re.findall(r"module\.[^.]+", self.path)]
        mod_key_parts.append(mname)
        tf_mod_key = ".".join(mod_key_parts)

        resolved = resolve_module_source(
            source_str,
            caller_dir=self.config.directory,
            root_dir=self.ev.root_dir,
            module_key=tf_mod_key,
            version=version_str,
            fetch=self.ev.fetch,
            cache_dir=self.ev.cache_dir,
        )
        child_cfg: ModuleConfig | None = None
        if resolved.local_path is not None:
            child_cfg = self.ev.load_cached_module_dir(resolved.local_path)

        # Provider mapping from `providers = { aws = aws.west }`
        provider_map: dict[str, str] = {}
        if "providers" in block.attributes and isinstance(block.attributes["providers"].expr, ObjectExpr):
            for item in block.attributes["providers"].expr.items:
                ck = item.raw_ident_key
                if ck is None and isinstance(item.key, LiteralExpr):
                    ck = str(item.key.value)
                pv = _expr_to_dotted(item.value)
                if ck and pv:
                    provider_map[ck] = pv

        # Module-level depends_on
        call_deps: list[str] = list(self.call_depends_on)
        if "depends_on" in block.attributes and isinstance(block.attributes["depends_on"].expr, TupleExpr):
            for dep_e in block.attributes["depends_on"].expr.items:
                for ch in _extract_static_refs(dep_e):
                    set_proxy: set[str] = set()
                    self._resolve_static_chain_to_ordering(ch, set_proxy)
                    call_deps.extend(sorted(set_proxy))

        meta_keys = {"source", "version", "count", "for_each", "providers", "depends_on"}
        base_path = f"{self.prefix}module.{mname}"
        rel_file = self._rel_file(block.span.file)

        def _make_child(
            child_path: str,
            child_name: str,
            scope: dict[str, TValue] | None,
        ) -> _ModuleInstance:
            bindings: dict[str, tuple[_ModuleInstance | None, Expr | None, TValue | None, str]] = {}
            for aname, attr in block.attributes.items():
                if aname in meta_keys:
                    continue
                if scope:
                    # Capture count/each scope by evaluating eagerly for scoped vars (or only if referencing each/count)
                    tv = self.eval_expr(attr.expr, local_scope=scope)
                    bindings[aname] = (None, None, tv, f"module call ({self.path or 'root'})")
                else:
                    bindings[aname] = (self, attr.expr, None, f"module call ({self.path or 'root'})")
            cm = _ModuleInstance(
                evaluator=self.ev,
                path=child_path,
                name=child_name,
                parent=self,
                config=child_cfg,
                resolved=resolved,
                var_bindings=bindings,
                provider_map=provider_map,
                call_comment=block.comment,
                call_file=rel_file,
                call_line=block.span.line,
                call_depends_on=call_deps,
            )
            self.ev.module_instances[child_path] = cm
            return cm

        instances: list[_ModuleInstance] = []
        mode = "single"
        if "count" in block.attributes:
            mode = "count"
            cv = self.eval_expr(block.attributes["count"].expr)
            n = 1 if cv.unknown else max(0, int(to_number(cv).val))
            for idx in range(n):
                scope = {"count": TValue(val={"index": TValue(val=idx)})}
                instances.append(_make_child(f"{base_path}[{idx}]", f"{mname}[{idx}]", scope))
        elif "for_each" in block.attributes:
            mode = "for_each"
            fv = self.eval_expr(block.attributes["for_each"].expr)
            entries: list[tuple[str, TValue]] = []
            if not fv.unknown and (fv.sensitive or (fv.is_list and any(it.sensitive for it in fv.val))):
                self.ev.diagnostics.append(
                    Diagnostic(
                        "error",
                        f"{base_path}: for_each uses a sensitive value; instance keys are hidden",
                        self._rel_file(block.span.file),
                        block.span.line,
                    )
                )
                entries = [("*", TValue(unknown=True, sensitive=True))]
            elif fv.unknown:
                entries = [("*", TValue(unknown=True))]
            elif fv.is_map:
                entries = [(str(k), fv.val[k]) for k in sorted(fv.val.keys())]
            elif fv.is_list:
                entries = [(str(to_string(it).val), it) for it in fv.val]
            for k_str, v_tv in entries:
                scope = {"each": TValue(val={"key": TValue(val=k_str), "value": v_tv})}
                instances.append(_make_child(f"{base_path}{_format_index_key(k_str)}", f"{mname}[{k_str}]", scope))
        else:
            instances.append(_make_child(base_path, mname, None))

        res = (instances, mode)
        self._child_modules_cache[mname] = res
        return res

    def _rel_file(self, fpath: str) -> str:
        return self.ev.display_path(fpath)

    # --- Expression Evaluator ---

    def eval_expr(self, expr: Expr, local_scope: dict[str, TValue] | None = None) -> TValue:
        scope = local_scope or {}

        # Check chained splats first: e.g. aws_subnet.private[*].id or list[*].a[0].b
        if isinstance(expr, (GetAttrExpr, IndexExpr)):
            unwrapped = _unwrap_splat_chain(expr)
            if unwrapped is not None:
                splat, ops = unwrapped
                return self._eval_splat_chain(splat, ops, scope)

        if isinstance(expr, LiteralExpr):
            return TValue(val=expr.value)

        if isinstance(expr, VarExpr):
            if expr.name in scope:
                return scope[expr.name]
            # Bare resource type or keyword handled by GetAttrExpr; fallback to unknown
            raise EvalError(f"unresolved identifier {expr.name!r}")

        if isinstance(expr, GetAttrExpr):
            return self._eval_getattr(expr, scope)

        if isinstance(expr, IndexExpr):
            base = self.eval_expr(expr.base, scope)
            idx = self.eval_expr(expr.index, scope)
            return self._apply_index(base, idx)

        if isinstance(expr, SplatExpr):
            return self._eval_splat_chain(expr, [], scope)

        if isinstance(expr, UnaryExpr):
            opv = self.eval_expr(expr.operand, scope)
            if opv.unknown:
                return TValue(unknown=True, sensitive=opv.sensitive, refs=opv.all_refs())
            if expr.op == "-":
                return TValue(val=normalize_number(-to_number(opv).val), sensitive=opv.sensitive, refs=opv.refs)
            if expr.op == "!":
                return TValue(val=(not to_bool(opv).val), sensitive=opv.sensitive, refs=opv.refs)
            raise EvalError(f"unknown unary operator {expr.op!r}")

        if isinstance(expr, BinaryExpr):
            return self._eval_binary(expr, scope)

        if isinstance(expr, ConditionalExpr):
            cond = self.eval_expr(expr.cond, scope)
            if cond.unknown:
                return TValue(unknown=True, sensitive=cond.sensitive, refs=cond.all_refs())
            b = to_bool(cond).val
            branch = self.eval_expr(expr.true_expr if b else expr.false_expr, scope)
            return branch.with_refs(cond.refs).mark_sensitive(branch.sensitive or cond.sensitive)

        if isinstance(expr, CallExpr):
            return self._eval_call(expr, scope)

        if isinstance(expr, TupleExpr):
            items = tuple(self.eval_expr(it, scope) for it in expr.items)
            return TValue(val=items)

        if isinstance(expr, ObjectExpr):
            mapping: dict[str, TValue] = {}
            obj_sens = False
            obj_refs: set[str] = set()
            for item in expr.items:
                if item.raw_ident_key is not None:
                    k_str = item.raw_ident_key
                else:
                    kv = self.eval_expr(item.key, scope)
                    obj_sens = obj_sens or kv.sensitive
                    obj_refs.update(kv.refs)
                    if kv.unknown:
                        return TValue(unknown=True, sensitive=obj_sens, refs=frozenset(obj_refs))
                    k_str = str(to_string(kv).val)
                mapping[k_str] = self.eval_expr(item.value, scope)
            return TValue(val=mapping, sensitive=obj_sens, refs=frozenset(obj_refs))

        if isinstance(expr, ForExpr):
            return self._eval_for(expr, scope)

        if isinstance(expr, TemplateExpr):
            return self._eval_template(expr, scope)

        if isinstance(expr, TemplateIfExpr):
            return self._eval_template_if(expr, scope)

        if isinstance(expr, TemplateForExpr):
            return self._eval_template_for(expr, scope)

        raise EvalError(f"unsupported expression node {type(expr).__name__}")

    def _eval_getattr(self, expr: GetAttrExpr, scope: dict[str, TValue]) -> TValue:
        # Handle special roots: var.x, local.x, path.x, terraform.workspace, data.type.name, module.x.y, resource_type.name
        if isinstance(expr.base, VarExpr):
            root = expr.base.name
            if root in scope:
                return self._apply_attr(scope[root], expr.attr)
            if root == "var":
                return self.get_var(expr.attr)
            if root == "local":
                return self.get_local(expr.attr)
            if root == "path":
                if expr.attr == "module":
                    mod_dir = self.config.directory if self.config else self.ev.root_dir
                    # Relative to the root like OpenTofu, also for modules outside it ("../shared").
                    rel = Path(os.path.relpath(mod_dir.resolve(), self.ev.root_dir.resolve()))
                    return TValue(val="." if str(rel) == "." else rel.as_posix())
                if expr.attr == "root":
                    return TValue(val=".")
                if expr.attr == "cwd":
                    return TValue(val="." if self.ev.deterministic else str(self.ev.root_dir))
            if root == "terraform":
                if expr.attr == "workspace":
                    return TValue(val=self.ev.workspace)
            if root == "module":
                # Bare `module.foo` (usually followed by `.output_name` or `[idx].output_name`)
                instances, mode = self.expand_child_module(expr.attr)
                if mode == "disabled":
                    return NULL_VAL
                if mode == "count":
                    return TValue(val=tuple(_LazyModuleProxy(m) for m in instances))
                if mode == "for_each":
                    out_m: dict[str, TValue] = {}
                    for m in instances:
                        key_m = re.search(r'\["(.*)"\]$', m.path)
                        k = json.loads(f'"{key_m.group(1)}"') if key_m else m.name
                        out_m[k] = _LazyModuleProxy(m)
                    return TValue(val=out_m)
                return _LazyModuleProxy(instances[0]) if instances else NULL_VAL
            if root == "data":
                # Handled by parent GetAttrExpr(GetAttrExpr(VarExpr("data"), rtype), rname)
                return TValue(val=("__data_type__", expr.attr))
            # Otherwise: managed resource `<rtype>.<rname>`
            if self.config and (root, expr.attr) in self.config.resources:
                return self.get_resource_or_data("managed", root, expr.attr)
            raise EvalError(f"undefined reference {root}.{expr.attr} in {self.path or 'root'}")

        # Handle `data.<rtype>.<rname>`
        if (
            isinstance(expr.base, GetAttrExpr)
            and isinstance(expr.base.base, VarExpr)
            and expr.base.base.name == "data"
        ):
            return self.get_resource_or_data("data", expr.base.attr, expr.attr)

        base = self.eval_expr(expr.base, scope)
        return self._apply_attr(base, expr.attr)

    def _apply_attr(self, base: TValue, attr: str) -> TValue:
        if isinstance(base, _LazyModuleProxy):
            return base.mod.get_output(attr)
        if base.unknown:
            unk_ref = (base.unknown_ref[0], f"{base.unknown_ref[1]}.{attr}".lstrip(".")) if base.unknown_ref else None
            return TValue(unknown=True, sensitive=base.sensitive, refs=base.refs, unknown_ref=unk_ref)
        if isinstance(base.val, dict):
            if attr in base.val:
                chosen: TValue = base.val[attr]
                return chosen.with_refs(base.refs).mark_sensitive(chosen.sensitive or base.sensitive)
            # If this object came from a resource/data instance, missing attributes are computed (unknown) or supplied!
            if base.unknown_ref is not None:
                inst_addr = base.unknown_ref[0]
                full_key = f"{inst_addr}.{attr}"
                if full_key in self.ev.supply_values:
                    return self.ev.supply_values[full_key].with_refs(frozenset({inst_addr}) | base.refs)
                return TValue(
                    unknown=True,
                    sensitive=base.sensitive,
                    refs=base.refs | frozenset({inst_addr}),
                    unknown_ref=(inst_addr, attr),
                )
            raise EvalError(f"object has no attribute {attr!r}")
        raise EvalError(f"cannot access attribute {attr!r} on {type(base.val).__name__}")

    def _apply_index(self, base: TValue, idx: TValue) -> TValue:
        sens = base.sensitive or idx.sensitive
        refs = base.refs | idx.refs
        if base.unknown or idx.unknown:
            return TValue(unknown=True, sensitive=sens, refs=base.all_refs() | idx.all_refs())
        if isinstance(base.val, tuple):
            i = int(to_number(idx).val)
            if i < 0 or i >= len(base.val):
                raise EvalError(f"list index {i} out of range (len {len(base.val)})")
            el: TValue = base.val[i]
            if isinstance(el, _LazyModuleProxy):
                return el
            return el.with_refs(refs).mark_sensitive(el.sensitive or sens)
        if isinstance(base.val, dict):
            k = str(to_string(idx).val)
            if k not in base.val:
                raise EvalError(f"map has no key {k!r}")
            el_m: TValue = base.val[k]
            if isinstance(el_m, _LazyModuleProxy):
                return el_m
            return el_m.with_refs(refs).mark_sensitive(el_m.sensitive or sens)
        raise EvalError(f"cannot index {type(base.val).__name__}")

    def _eval_splat_chain(
        self,
        splat: SplatExpr,
        ops: list[tuple[str, Any]],
        scope: dict[str, TValue],
    ) -> TValue:
        base = self.eval_expr(splat.base, scope)
        if base.unknown:
            return TValue(unknown=True, sensitive=base.sensitive, refs=base.all_refs())
        if base.is_null:
            return TValue(val=(), sensitive=base.sensitive, refs=base.refs)
        items: tuple[TValue, ...] = base.val if base.is_list else (base,)
        out: list[TValue] = []
        for item in items:
            cur = item
            for kind, arg in ops:
                if kind == "attr":
                    cur = self._apply_attr(cur, arg)
                else:
                    idx_tv = self.eval_expr(arg, scope)
                    cur = self._apply_index(cur, idx_tv)
            out.append(cur)
        return TValue(val=tuple(out), sensitive=base.sensitive, refs=base.refs)

    def _eval_binary(self, expr: BinaryExpr, scope: dict[str, TValue]) -> TValue:
        op = expr.op
        if op == "&&":
            left = self.eval_expr(expr.left, scope)
            if not left.unknown and not to_bool(left).val:
                return TValue(val=False, sensitive=left.sensitive, refs=left.refs)
            right = self.eval_expr(expr.right, scope)
            sens = left.sensitive or right.sensitive
            refs = left.refs | right.refs
            if left.unknown or right.unknown:
                if not right.unknown and not to_bool(right).val:
                    return TValue(val=False, sensitive=sens, refs=refs)
                return TValue(unknown=True, sensitive=sens, refs=left.all_refs() | right.all_refs())
            return TValue(val=(to_bool(left).val and to_bool(right).val), sensitive=sens, refs=refs)

        if op == "||":
            left = self.eval_expr(expr.left, scope)
            if not left.unknown and to_bool(left).val:
                return TValue(val=True, sensitive=left.sensitive, refs=left.refs)
            right = self.eval_expr(expr.right, scope)
            sens = left.sensitive or right.sensitive
            refs = left.refs | right.refs
            if left.unknown or right.unknown:
                if not right.unknown and to_bool(right).val:
                    return TValue(val=True, sensitive=sens, refs=refs)
                return TValue(unknown=True, sensitive=sens, refs=left.all_refs() | right.all_refs())
            return TValue(val=(to_bool(left).val or to_bool(right).val), sensitive=sens, refs=refs)

        left = self.eval_expr(expr.left, scope)
        right = self.eval_expr(expr.right, scope)

        if op == "==":
            return tvalue_equals(left, right)
        if op == "!=":
            eq = tvalue_equals(left, right)
            if eq.unknown:
                return eq
            return TValue(val=(not eq.val), sensitive=eq.sensitive, refs=eq.refs)

        sens = left.sensitive or right.sensitive
        refs = left.refs | right.refs
        if left.unknown or right.unknown:
            return TValue(unknown=True, sensitive=sens, refs=left.all_refs() | right.all_refs())

        ln = to_number(left).val
        rn = to_number(right).val
        if op == "+":
            return TValue(val=normalize_number(ln + rn), sensitive=sens, refs=refs)
        if op == "-":
            return TValue(val=normalize_number(ln - rn), sensitive=sens, refs=refs)
        if op == "*":
            return TValue(val=normalize_number(ln * rn), sensitive=sens, refs=refs)
        if op == "/":
            if rn == 0:
                raise EvalError("division by zero")
            return TValue(val=normalize_number(ln / rn), sensitive=sens, refs=refs)
        if op == "%":
            if rn == 0:
                raise EvalError("modulo by zero")
            return TValue(val=normalize_number(ln % rn), sensitive=sens, refs=refs)
        if op == "<":
            return TValue(val=(ln < rn), sensitive=sens, refs=refs)
        if op == "<=":
            return TValue(val=(ln <= rn), sensitive=sens, refs=refs)
        if op == ">":
            return TValue(val=(ln > rn), sensitive=sens, refs=refs)
        if op == ">=":
            return TValue(val=(ln >= rn), sensitive=sens, refs=refs)
        raise EvalError(f"unknown binary operator {op!r}")

    def _eval_call(self, expr: CallExpr, scope: dict[str, TValue]) -> TValue:
        # Special lazy forms: try() and can()
        if expr.name == "try":
            last_err: Exception | None = None
            for arg_expr in expr.args:
                try:
                    return self.eval_expr(arg_expr, scope)
                except Exception as exc:
                    last_err = exc
            raise EvalError(f"try: all expressions failed ({last_err})")

        if expr.name == "can":
            if len(expr.args) != 1:
                raise EvalError("can() requires exactly 1 argument")
            try:
                res = self.eval_expr(expr.args[0], scope)
                return TValue(val=True, sensitive=res.sensitive, refs=res.refs)
            except Exception:
                return TValue(val=False)

        # Evaluate arguments (handle ... expansion on final argument)
        eval_args: list[TValue] = []
        for i, arg_expr in enumerate(expr.args):
            av = self.eval_expr(arg_expr, scope)
            if expr.expand_final and i == len(expr.args) - 1:
                if av.unknown:
                    return TValue(unknown=True, sensitive=av.sensitive, refs=av.all_refs())
                if not av.is_list:
                    raise EvalError("cannot expand non-list argument with ...")
                eval_args.extend(av.val)
            else:
                eval_args.append(av)

        fn = BUILTIN_FUNCTIONS.get(expr.name)
        if fn is None:
            # Provider-defined function like provider::aws::arn_parse -> unknown
            sens = any(a.has_sensitive() for a in eval_args)
            refs: set[str] = set()
            for a in eval_args:
                refs.update(a.all_refs())
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
        try:
            return fn(eval_args, self.eval_ctx())
        except FunctionError as exc:
            raise EvalError(f"{expr.name}(): {exc}") from exc

    def _eval_for(self, expr: ForExpr, scope: dict[str, TValue]) -> TValue:
        coll = self.eval_expr(expr.coll, scope)
        if coll.unknown:
            return TValue(unknown=True, sensitive=coll.sensitive, refs=coll.all_refs())

        pairs: list[tuple[TValue, TValue]] = []
        if coll.is_list:
            for idx, it in enumerate(coll.val):
                pairs.append((TValue(val=idx, sensitive=coll.sensitive, refs=coll.refs), it))
        elif coll.is_map:
            for k in sorted(coll.val.keys()):
                pairs.append((TValue(val=k, sensitive=coll.sensitive, refs=coll.refs), coll.val[k]))
        else:
            raise EvalError(f"for expression requires list or map, got {type(coll.val).__name__}")

        if not expr.is_object:
            out_list: list[TValue] = []
            for k_tv, v_tv in pairs:
                child_scope = dict(scope)
                if expr.key_var is not None:
                    child_scope[expr.key_var] = k_tv
                child_scope[expr.val_var] = v_tv
                if expr.cond_expr is not None:
                    cv = self.eval_expr(expr.cond_expr, child_scope)
                    if cv.unknown:
                        return TValue(unknown=True, sensitive=coll.sensitive or cv.sensitive, refs=coll.all_refs() | cv.all_refs())
                    if not to_bool(cv).val:
                        continue
                out_list.append(self.eval_expr(expr.val_expr, child_scope))
            return TValue(val=tuple(out_list), sensitive=coll.sensitive, refs=coll.refs)

        out_obj: dict[str, Any] = {}
        for k_tv, v_tv in pairs:
            child_scope = dict(scope)
            if expr.key_var is not None:
                child_scope[expr.key_var] = k_tv
            child_scope[expr.val_var] = v_tv
            if expr.cond_expr is not None:
                cv = self.eval_expr(expr.cond_expr, child_scope)
                if cv.unknown:
                    return TValue(unknown=True, sensitive=coll.sensitive or cv.sensitive, refs=coll.all_refs() | cv.all_refs())
                if not to_bool(cv).val:
                    continue
            assert expr.key_expr is not None
            ek = self.eval_expr(expr.key_expr, child_scope)
            if ek.unknown:
                return TValue(unknown=True, sensitive=coll.sensitive or ek.sensitive, refs=coll.all_refs() | ek.all_refs())
            ev = self.eval_expr(expr.val_expr, child_scope).with_refs(ek.refs).mark_sensitive(ek.sensitive)
            ks = str(to_string(ek).val)
            if expr.group:
                out_obj.setdefault(ks, []).append(ev)
            else:
                out_obj[ks] = ev

        if expr.group:
            final_map = {k: TValue(val=tuple(v)) for k, v in out_obj.items()}
        else:
            final_map = out_obj
        return TValue(val=final_map, sensitive=coll.sensitive, refs=coll.refs)

    def _eval_template(self, expr: TemplateExpr, scope: dict[str, TValue]) -> TValue:
        # Unwrapped single interpolation: "${expr}" returns the typed value, not a string!
        if len(expr.parts) == 1 and not isinstance(expr.parts[0], LiteralExpr):
            return self.eval_expr(expr.parts[0], scope)
        return self._concat_template_parts(expr.parts, scope)

    def _concat_template_parts(self, parts: tuple[Expr, ...], scope: dict[str, TValue]) -> TValue:
        chunks: list[str] = []
        sens = False
        refs: set[str] = set()
        any_unk = False
        for p in parts:
            tv = self.eval_expr(p, scope)
            sens = sens or tv.has_sensitive()
            refs.update(tv.all_refs())
            if tv.unknown:
                any_unk = True
            else:
                chunks.append(str(to_string(tv).val))
        if any_unk:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
        return TValue(val="".join(chunks), sensitive=sens, refs=frozenset(refs))

    def _eval_template_if(self, expr: TemplateIfExpr, scope: dict[str, TValue]) -> TValue:
        cv = self.eval_expr(expr.cond, scope)
        if cv.unknown:
            return TValue(unknown=True, sensitive=cv.sensitive, refs=cv.all_refs())
        branch = expr.true_parts if to_bool(cv).val else expr.false_parts
        res = self._concat_template_parts(branch, scope)
        return res.with_refs(cv.refs).mark_sensitive(res.sensitive or cv.sensitive)

    def _eval_template_for(self, expr: TemplateForExpr, scope: dict[str, TValue]) -> TValue:
        coll = self.eval_expr(expr.coll, scope)
        if coll.unknown:
            return TValue(unknown=True, sensitive=coll.sensitive, refs=coll.all_refs())
        pairs: list[tuple[TValue, TValue]] = []
        if coll.is_list:
            pairs = [(TValue(val=i), it) for i, it in enumerate(coll.val)]
        elif coll.is_map:
            pairs = [(TValue(val=k), coll.val[k]) for k in sorted(coll.val.keys())]
        chunks: list[str] = []
        sens = coll.sensitive
        refs: set[str] = set(coll.refs)
        any_unk = False
        for k_tv, v_tv in pairs:
            child_scope = dict(scope)
            if expr.key_var is not None:
                child_scope[expr.key_var] = k_tv
            child_scope[expr.val_var] = v_tv
            part = self._concat_template_parts(expr.body_parts, child_scope)
            sens = sens or part.sensitive
            refs.update(part.all_refs())
            if part.unknown:
                any_unk = True
            else:
                chunks.append(str(part.val))
        if any_unk:
            return TValue(unknown=True, sensitive=sens, refs=frozenset(refs))
        return TValue(val="".join(chunks), sensitive=sens, refs=frozenset(refs))

    # --- Full traversal to force evaluation of all resources, outputs, and child modules ---

    def evaluate_all(self) -> None:
        if self.config is None:
            return
        self._ensure_providers()

        # Evaluate all variables & locals so they appear in module inspector
        for vname in self.config.variables:
            try:
                self.get_var(vname)
            except Exception as exc:
                self.ev.diagnostics.append(Diagnostic("warning", f"var.{vname}: {exc}", self._rel_file(self.config.variables[vname].span.file), self.config.variables[vname].span.line))
        for lname in self.config.locals:
            try:
                self.get_local(lname)
            except Exception as exc:
                self.ev.diagnostics.append(Diagnostic("warning", f"local.{lname}: {exc}", self._rel_file(self.config.locals[lname].span.file), self.config.locals[lname].span.line))

        # Evaluate all data sources and managed resources
        for rtype, rname in self.config.data_sources:
            try:
                self.get_resource_or_data("data", rtype, rname)
            except Exception as exc:
                b = self.config.data_sources[(rtype, rname)]
                self.ev.diagnostics.append(Diagnostic("warning", f"data.{rtype}.{rname}: {exc}", self._rel_file(b.span.file), b.span.line))
        for rtype, rname in self.config.resources:
            try:
                self.get_resource_or_data("managed", rtype, rname)
            except Exception as exc:
                b = self.config.resources[(rtype, rname)]
                self.ev.diagnostics.append(Diagnostic("warning", f"{rtype}.{rname}: {exc}", self._rel_file(b.span.file), b.span.line))

        # Expand & recursively evaluate all child modules
        for mname in self.config.modules:
            try:
                children, _mode = self.expand_child_module(mname)
                for ch in children:
                    ch.evaluate_all()
            except Exception as exc:
                b = self.config.modules[mname]
                self.ev.diagnostics.append(Diagnostic("warning", f"module.{mname}: {exc}", self._rel_file(b.span.file), b.span.line))

        # Evaluate all outputs
        for oname in self.config.outputs:
            try:
                self.get_output(oname)
            except Exception as exc:
                b = self.config.outputs[oname]
                self.ev.diagnostics.append(Diagnostic("warning", f"output.{oname}: {exc}", self._rel_file(b.span.file), b.span.line))

        # Record moved blocks prefixed with this module path
        for mv in self.config.moved:
            self.ev.moved.append(
                {
                    "from": f"{self.prefix}{mv.from_addr}",
                    "to": f"{self.prefix}{mv.to_addr}",
                }
            )


class _LazyModuleProxy(TValue):
    """Internal proxy representing a module instance so `module.foo.bar` evaluates `bar` on demand."""

    mod: _ModuleInstance

    def __init__(self, mod: _ModuleInstance) -> None:
        object.__setattr__(self, "mod", mod)
        object.__setattr__(self, "val", None)
        object.__setattr__(self, "unknown", False)
        object.__setattr__(self, "sensitive", False)
        object.__setattr__(self, "refs", frozenset())
        object.__setattr__(self, "unknown_ref", None)


def _expr_to_dotted(expr: Expr) -> str:
    if isinstance(expr, VarExpr):
        return expr.name
    if isinstance(expr, GetAttrExpr):
        left = _expr_to_dotted(expr.base)
        return f"{left}.{expr.attr}" if left else expr.attr
    return ""


class Evaluator:
    """Top-level static evaluator for an OpenTofu/Terraform root module."""

    def __init__(
        self,
        root_dir: Path,
        *,
        var_files: list[Path] | None = None,
        cli_vars: dict[str, str] | None = None,
        values_file: Path | None = None,
        fetch: bool = False,
        cache_dir: Path | None = None,
        workspace: str = "default",
        deterministic: bool = False,
    ) -> None:
        self.root_dir = root_dir.resolve()
        self.var_files = var_files or []
        self.cli_vars = cli_vars or {}
        self.values_file = values_file
        self.fetch = fetch
        self.cache_dir = cache_dir
        self.workspace = workspace
        self.deterministic = deterministic  # nothing in the result depends on the time or the checkout location

        self._dir_cache: dict[Path, ModuleConfig] = {}
        self.instances: dict[str, EvaluatedInstance] = {}
        self.module_instances: dict[str, _ModuleInstance] = {}
        self.moved: list[dict[str, str]] = []
        self.diagnostics: list[Diagnostic] = []
        self.supply_values: dict[str, TValue] = load_supply_values(self.root_dir, self.values_file)

    def display_path(self, fpath: str) -> str:
        """`fpath` relative to the root directory; files outside it stay absolute unless `deterministic`."""
        if not fpath or not os.path.isabs(fpath):
            return fpath
        path = Path(fpath).resolve()
        if path.is_relative_to(self.root_dir):
            return str(path.relative_to(self.root_dir))
        if not self.deterministic:
            return fpath
        cache = CACHE_DIR.resolve()
        if path.is_relative_to(cache):
            return f"~/.cache/yuba/{path.relative_to(cache).as_posix()}"
        return Path(os.path.relpath(path, self.root_dir)).as_posix()

    def _finish_diagnostic(self, d: Diagnostic, message: str) -> Diagnostic:
        if not self.deterministic:
            return Diagnostic(d.severity, message, d.file, d.line)
        # OS errors quote absolute paths.
        message = message.replace(f"{self.root_dir}{os.sep}", "").replace(str(CACHE_DIR.resolve()), "~/.cache/yuba")
        return Diagnostic(d.severity, message, self.display_path(d.file), d.line)

    def load_cached_module_dir(self, directory: Path) -> ModuleConfig:
        resolved = directory.resolve()
        if resolved not in self._dir_cache:
            cfg = load_module_dir(resolved)
            self._dir_cache[resolved] = cfg
            self.diagnostics.extend(cfg.diagnostics)
        return self._dir_cache[resolved]

    def evaluate(self) -> EvaluationResult:
        root_cfg = self.load_cached_module_dir(self.root_dir)
        tfvars, tfv_diags = load_tfvars_files(self.root_dir, self.var_files)
        self.diagnostics.extend(tfv_diags)

        root_bindings: dict[str, tuple[_ModuleInstance | None, Expr | None, TValue | None, str]] = {}
        for vname, (vexpr, origin) in tfvars.items():
            root_bindings[vname] = (None, vexpr, None, self.display_path(origin))

        # CLI -var overrides tfvars
        for vname, raw_val in self.cli_vars.items():
            decl = root_cfg.variables.get(vname)
            tval: TValue
            try:
                parsed_e = parse_expr_string(raw_val)
                # If raw_val looks like a bare word and isn't true/false/null, treat as string
                if isinstance(parsed_e, VarExpr):
                    tval = TValue(val=raw_val)
                else:
                    # Quick literal eval via temp root
                    tval = _eval_simple_cli_expr(parsed_e, raw_val)
            except Exception:
                tval = TValue(val=raw_val)
            if decl and "type" in decl.attributes and decl.attributes["type"].raw.strip() == "string":
                tval = TValue(val=raw_val)
            root_bindings[vname] = (None, None, tval, "-var")

        root_mod = _ModuleInstance(
            evaluator=self,
            path="",
            name="root",
            parent=None,
            config=root_cfg,
            resolved=ResolvedModule(local_path=self.root_dir, source=".", kind="local"),
            var_bindings=root_bindings,
            provider_map={},
            call_file="",
            call_line=1,
        )
        self.module_instances[""] = root_mod
        root_mod.evaluate_all()

        # Build ModuleNode metadata including downstream consumers for variables & locals
        var_consumers: dict[str, set[str]] = {}
        local_consumers: dict[str, set[str]] = {}
        for addr, inst in self.instances.items():
            for vr in inst.var_refs:
                var_consumers.setdefault(vr, set()).add(addr)
            for lr in inst.local_refs:
                local_consumers.setdefault(lr, set()).add(addr)

        redactor = self._build_redactor()
        modules_out: dict[str, ModuleNode] = {}
        for mpath, m in self.module_instances.items():
            parent_path = m.parent.path if m.parent is not None else ""
            mnode = ModuleNode(
                path=mpath,
                name=m.name,
                parent_path=parent_path,
                source=m.resolved.source,
                source_kind=m.resolved.kind,
                version=m.resolved.version,
                ref=m.resolved.ref,
                commit=m.resolved.commit,
                is_placeholder=m.resolved.is_placeholder,
                error=m.resolved.error,
                comment=m.call_comment,
                file=m.call_file,
                line=m.call_line,
            )
            if m.config is not None:
                for vname, vblock in sorted(m.config.variables.items()):
                    tv = m._var_cache.get(vname, NULL_VAL)
                    desc = ""
                    if "description" in vblock.attributes:
                        try:
                            dv = m.eval_expr(vblock.attributes["description"].expr)
                            if dv.is_string:
                                desc = str(dv.val)
                        except Exception:
                            pass
                    full_vkey = f"{m.prefix}{vname}"
                    mnode.variables.append(
                        {
                            "name": vname,
                            "address": f"{m.prefix}var.{vname}",
                            **redactor.binding(vname, tv),
                            "unknown": tv.unknown,
                            "type": vblock.attributes["type"].raw.strip() if "type" in vblock.attributes else "any",
                            "description": desc,
                            "origin": m._var_origin.get(vname, "unset"),
                            "file": m._rel_file(vblock.span.file),
                            "line": vblock.span.line,
                            "consumers": sorted(var_consumers.get(full_vkey, set())),
                        }
                    )
                for lname, lattr in sorted(m.config.locals.items()):
                    tv = m._local_cache.get(lname, NULL_VAL)
                    full_lkey = f"{m.prefix}{lname}"
                    mnode.locals.append(
                        {
                            "name": lname,
                            "address": f"{m.prefix}local.{lname}",
                            **redactor.binding(lname, tv),
                            "unknown": tv.unknown,
                            "file": m._rel_file(lattr.span.file),
                            "line": lattr.span.line,
                            "consumers": sorted(local_consumers.get(full_lkey, set())),
                        }
                    )
                for oname, oblock in sorted(m.config.outputs.items()):
                    tv = m._output_cache.get(oname, NULL_VAL)
                    desc = ""
                    if "description" in oblock.attributes:
                        try:
                            dv = m.eval_expr(oblock.attributes["description"].expr)
                            if dv.is_string:
                                desc = str(dv.val)
                        except Exception:
                            pass
                    mnode.outputs.append(
                        {
                            "name": oname,
                            "address": f"{m.prefix}output.{oname}",
                            **redactor.binding(oname, tv),
                            "unknown": tv.unknown,
                            "description": desc,
                            "file": m._rel_file(oblock.span.file),
                            "line": oblock.span.line,
                            "upstream": sorted(r for r in tv.all_refs() if _is_resource_or_data_ref(r) and r in self.instances),
                        }
                    )
            modules_out[mpath] = mnode

        # Build value-flow edges & ordering edges
        vf_edges: list[dict[str, Any]] = []
        ord_edges: list[dict[str, Any]] = []
        seen_ord: set[tuple[str, str]] = set()

        # Index instances by unindexed address prefix for resolving static ordering refs
        by_base_addr: dict[str, list[str]] = {}
        by_module_prefix: dict[str, list[str]] = {}
        for addr, inst in self.instances.items():
            base = re.sub(r"\[.*\]$", "", addr)
            by_base_addr.setdefault(base, []).append(addr)
            if inst.module_path:
                mbase = re.sub(r"\[.*\]$", "", inst.module_path)
                by_module_prefix.setdefault(mbase, []).append(addr)

        for target_addr, inst in sorted(self.instances.items()):
            for src_addr, attr_names in sorted(inst.value_flow_attrs.items()):
                if src_addr not in self.instances or src_addr == target_addr:
                    continue
                vf_edges.append(
                    {
                        "id": f"vf:{src_addr}->{target_addr}",
                        "source": src_addr,
                        "target": target_addr,
                        "kind": "value_flow",
                        "label": ", ".join(sorted(attr_names)[:3]),
                        "attrs": sorted(attr_names),
                    }
                )
                if (src_addr, target_addr) not in seen_ord:
                    seen_ord.add((src_addr, target_addr))
                    ord_edges.append(
                        {
                            "id": f"ord:{src_addr}->{target_addr}",
                            "source": src_addr,
                            "target": target_addr,
                            "kind": "ordering",
                            "label": ", ".join(sorted(attr_names)[:3]),
                        }
                    )

            for static_ref in sorted(inst.ordering_refs):
                resolved_srcs = by_base_addr.get(static_ref) or by_module_prefix.get(static_ref) or []
                for src_addr in resolved_srcs:
                    if src_addr == target_addr or (src_addr, target_addr) in seen_ord:
                        continue
                    seen_ord.add((src_addr, target_addr))
                    ord_edges.append(
                        {
                            "id": f"ord:{src_addr}->{target_addr}",
                            "source": src_addr,
                            "target": target_addr,
                            "kind": "ordering",
                            "label": "depends_on" if any(static_ref.endswith(d) for d in inst.depends_on) else "ref",
                        }
                    )

        providers_out = {
            k: {"name": v.name, "alias": v.alias, "region": v.region, "default_tags": v.default_tags}
            for k, v in root_mod._providers.items()
        }

        return EvaluationResult(
            root_dir=self.root_dir,
            instances=self.instances,
            modules=modules_out,
            root_outputs=dict(root_mod._output_cache),
            value_flow_edges=vf_edges,
            ordering_edges=ord_edges,
            moved=self.moved,
            diagnostics=[
                self._finish_diagnostic(d, message)
                for d, message in zip(
                    self.diagnostics, redactor.diagnostics([d.message for d in self.diagnostics]), strict=True
                )
            ],
            providers=providers_out,
            redactor=redactor,
            deterministic=self.deterministic,
        )

    def _build_redactor(self) -> Redactor:
        """Collect every secret of the evaluated configuration, keyed by the ref that carries it onwards."""
        redactor = Redactor()
        for m in self.module_instances.values():
            for vname, vblock in (m.config.variables if m.config else {}).items():
                if "sensitive" in vblock.attributes and vblock.attributes["sensitive"].raw.strip() == "true":
                    redactor.add_secret_address(f"var.{vname}")
            for vname, tv in m._var_cache.items():
                redactor.learn(f"var:{m.prefix}{vname}", vname, tv)
            for lname, tv in m._local_cache.items():
                redactor.learn(f"local:{m.prefix}{lname}", lname, tv)
            for oname, tv in m._output_cache.items():
                redactor.learn(f"output:{m.prefix}{oname}", oname, tv)
        for addr, inst in self.instances.items():
            forced = type_secret_attrs(inst)
            for aname, tv in inst.attributes.items():
                redactor.learn(addr, aname, tv, force=aname in forced)
            for btype, rows in inst.nested_blocks.items():
                for row in rows:
                    redactor.learn(addr, "", TValue(val=row), force=btype in forced)
        return redactor


def _eval_simple_cli_expr(expr: Expr, raw: str) -> TValue:
    if isinstance(expr, LiteralExpr):
        return TValue(val=expr.value)
    if isinstance(expr, TupleExpr):
        return TValue(val=tuple(_eval_simple_cli_expr(i, raw) for i in expr.items))
    if isinstance(expr, ObjectExpr):
        m: dict[str, TValue] = {}
        for item in expr.items:
            k = item.raw_ident_key or (str(item.key.value) if isinstance(item.key, LiteralExpr) else "")
            m[k] = _eval_simple_cli_expr(item.value, raw)
        return TValue(val=m)
    return TValue(val=raw)
