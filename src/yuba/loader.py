"""Module directory loader with .tofu precedence, override merging, and tfvars loading."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yuba.ast_nodes import Attr, Block, Diagnostic, Expr, LiteralExpr, ParsedFile, SourceSpan
from yuba.hcl_parser import parse_file, parse_tfvars_file
from yuba.values import TValue, from_python


def clean_comment(raw: str) -> str:
    """Filter out noisy divider lines, license headers, and formatting artifacts from leading comments."""
    if not raw.strip():
        return ""
    lines: list[str] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        # Skip divider-only lines like "======", "------", "######", "******"
        if re.fullmatch(r"[-=#*~_+./\\ ]{3,}", s):
            continue
        # Skip common SPDX / license / linter directives
        low = s.lower()
        if low.startswith(("spdx-license", "copyright ", "licensed under", "tfsec:", "checkov:", "tflint-ignore")):
            continue
        lines.append(s)
    return "\n".join(lines).strip()


@dataclass
class MovedEntry:
    from_addr: str
    to_addr: str
    span: SourceSpan


@dataclass
class ModuleConfig:
    """Merged AST representation of a single OpenTofu/Terraform module directory."""

    directory: Path
    resources: dict[tuple[str, str], Block] = field(default_factory=dict)
    data_sources: dict[tuple[str, str], Block] = field(default_factory=dict)
    modules: dict[str, Block] = field(default_factory=dict)
    variables: dict[str, Block] = field(default_factory=dict)
    outputs: dict[str, Block] = field(default_factory=dict)
    locals: dict[str, Attr] = field(default_factory=dict)
    providers: list[Block] = field(default_factory=list)
    terraform_blocks: list[Block] = field(default_factory=list)
    moved: list[MovedEntry] = field(default_factory=list)
    removed: list[Block] = field(default_factory=list)
    imports: list[Block] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    files_loaded: list[str] = field(default_factory=list)


def _is_override_file(name: str) -> bool:
    for ext in (".tofu.json", ".tf.json", ".tofu", ".tf"):
        if name.endswith(ext):
            stem = name[: -len(ext)]
            return stem == "override" or stem.endswith("_override")
    return False


def _file_stem_and_priority(name: str) -> tuple[str, int] | None:
    """Return (stem, priority) where higher priority wins (.tofu > .tf)."""
    if name.endswith(".tofu"):
        return name[:-5], 4
    if name.endswith(".tofu.json"):
        return name[:-10], 3
    if name.endswith(".tf"):
        return name[:-3], 2
    if name.endswith(".tf.json"):
        return name[:-8], 1
    return None


def _select_module_files(directory: Path) -> tuple[list[Path], list[Path]]:
    """Select primary and override files honoring .tofu over .tf precedence."""
    primary_by_stem: dict[str, tuple[int, Path]] = {}
    override_by_stem: dict[str, tuple[int, Path]] = {}

    if not directory.is_dir():
        return [], []

    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.name.startswith("."):
            continue
        info = _file_stem_and_priority(entry.name)
        if info is None:
            continue
        stem, prio = info
        bucket = override_by_stem if _is_override_file(entry.name) else primary_by_stem
        existing = bucket.get(stem)
        if existing is None or prio > existing[0]:
            bucket[stem] = (prio, entry)

    primary = [p for _, (_, p) in sorted(primary_by_stem.items())]
    overrides = [p for _, (_, p) in sorted(override_by_stem.items())]
    return primary, overrides


def _merge_override_block(base: Block, ovr: Block) -> None:
    """Merge an override block into a primary block following OpenTofu semantics."""
    for name, attr in ovr.attributes.items():
        base.attributes[name] = attr

    if ovr.blocks:
        ovr_types = {b.type for b in ovr.blocks}
        # Special case: lifecycle block merges attributes individually, and `enabled` is ignored in overrides!
        if "lifecycle" in ovr_types:
            base_lc = next((b for b in base.blocks if b.type == "lifecycle"), None)
            for ob in ovr.blocks:
                if ob.type != "lifecycle":
                    continue
                if base_lc is None:
                    new_lc = Block(type="lifecycle", labels=[], span=ob.span)
                    for k, v in ob.attributes.items():
                        if k == "enabled":
                            continue
                        new_lc.attributes[k] = v
                    base.blocks.append(new_lc)
                    base_lc = new_lc
                else:
                    for k, v in ob.attributes.items():
                        if k == "enabled":
                            continue
                        base_lc.attributes[k] = v

        # Non-lifecycle nested blocks of the same type replace existing ones of that type
        non_lc_types = ovr_types - {"lifecycle"}
        if non_lc_types:
            base.blocks = [b for b in base.blocks if b.type not in non_lc_types]
            base.blocks.extend(b for b in ovr.blocks if b.type in non_lc_types)


def _addr_expr_to_str(expr: Expr | None, raw: str) -> str:
    if raw.strip():
        return raw.strip()
    if isinstance(expr, LiteralExpr) and isinstance(expr.value, str):
        return expr.value
    return ""


def _ingest_file(cfg: ModuleConfig, pf: ParsedFile, *, is_override: bool) -> None:
    cfg.diagnostics.extend(pf.diagnostics)
    cfg.files_loaded.append(pf.path)

    for block in pf.blocks:
        block.comment = clean_comment(block.comment)
        btype = block.type

        if btype == "resource" and len(block.labels) >= 2:
            key = (block.labels[0], block.labels[1])
            if is_override and key in cfg.resources:
                _merge_override_block(cfg.resources[key], block)
            else:
                cfg.resources[key] = block
        elif btype == "data" and len(block.labels) >= 2:
            key = (block.labels[0], block.labels[1])
            if is_override and key in cfg.data_sources:
                _merge_override_block(cfg.data_sources[key], block)
            else:
                cfg.data_sources[key] = block
        elif btype == "module" and len(block.labels) >= 1:
            mname = block.labels[0]
            if is_override and mname in cfg.modules:
                _merge_override_block(cfg.modules[mname], block)
            else:
                cfg.modules[mname] = block
        elif btype == "variable" and len(block.labels) >= 1:
            vname = block.labels[0]
            if is_override and vname in cfg.variables:
                _merge_override_block(cfg.variables[vname], block)
            else:
                cfg.variables[vname] = block
        elif btype == "output" and len(block.labels) >= 1:
            oname = block.labels[0]
            if is_override and oname in cfg.outputs:
                _merge_override_block(cfg.outputs[oname], block)
            else:
                cfg.outputs[oname] = block
        elif btype == "locals":
            for k, attr in block.attributes.items():
                cfg.locals[k] = attr
        elif btype == "provider":
            if is_override and block.labels:
                pname = block.labels[0]
                palias = block.attributes.get("alias")
                palias_raw = palias.raw.strip().strip('"') if palias else ""
                matched = False
                for existing in cfg.providers:
                    if existing.labels and existing.labels[0] == pname:
                        ea = existing.attributes.get("alias")
                        ea_raw = ea.raw.strip().strip('"') if ea else ""
                        if ea_raw == palias_raw:
                            _merge_override_block(existing, block)
                            matched = True
                            break
                if not matched:
                    cfg.providers.append(block)
            else:
                cfg.providers.append(block)
        elif btype == "terraform":
            cfg.terraform_blocks.append(block)
        elif btype == "moved":
            from_attr = block.attributes.get("from")
            to_attr = block.attributes.get("to")
            if from_attr and to_attr:
                cfg.moved.append(
                    MovedEntry(
                        from_addr=_addr_expr_to_str(from_attr.expr, from_attr.raw),
                        to_addr=_addr_expr_to_str(to_attr.expr, to_attr.raw),
                        span=block.span,
                    )
                )
        elif btype == "removed":
            cfg.removed.append(block)
        elif btype == "import":
            cfg.imports.append(block)


def load_module_dir(directory: Path) -> ModuleConfig:
    """Load and merge all HCL/JSON configuration files in a module directory."""
    cfg = ModuleConfig(directory=directory.resolve())
    primary, overrides = _select_module_files(cfg.directory)
    for f in primary:
        _ingest_file(cfg, parse_file(f), is_override=False)
    for f in overrides:
        _ingest_file(cfg, parse_file(f), is_override=True)
    return cfg


def load_tfvars_files(
    root_dir: Path,
    extra_var_files: list[Path] | None = None,
) -> tuple[dict[str, tuple[Expr, str]], list[Diagnostic]]:
    """Load terraform.tfvars, *.auto.tfvars, and explicit -var-file files in OpenTofu precedence order.

    Returns mapping: var_name -> (Expr, origin_file_display).
    """
    ordered: list[Path] = []
    for base_name in ("terraform.tfvars", "terraform.tfvars.json"):
        p = root_dir / base_name
        if p.is_file():
            ordered.append(p)
    auto_files = sorted(
        [
            p
            for p in root_dir.iterdir()
            if p.is_file() and (p.name.endswith(".auto.tfvars") or p.name.endswith(".auto.tfvars.json"))
        ],
        key=lambda p: p.name,
    )
    ordered.extend(auto_files)
    if extra_var_files:
        ordered.extend(extra_var_files)

    result: dict[str, tuple[Expr, str]] = {}
    diags: list[Diagnostic] = []
    for f in ordered:
        attrs, fdiags = parse_tfvars_file(f)
        diags.extend(fdiags)
        try:
            origin = str(f.resolve().relative_to(root_dir.resolve()))
        except ValueError:
            origin = str(f)
        for name, attr in attrs.items():
            result[name] = (attr.expr, origin)
    return result, diags


def load_supply_values(root_dir: Path, values_file: Path | None = None) -> dict[str, TValue]:
    """Load optional yuba.values.json providing known values for variables or computed attributes.

    Format:
    {
      "variables": {"var_name": <value>},
      "attributes": {"aws_vpc.main.id": "vpc-12345"}
    }
    or flat {"aws_vpc.main.id": "vpc-12345"}.
    """
    path = values_file or (root_dir / "yuba.values.json")
    if not path.is_file():
        return {}
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, TValue] = {}
    if "variables" in data and isinstance(data["variables"], dict):
        for k, v in data["variables"].items():
            out[f"var.{k}"] = from_python(v)
    if "attributes" in data and isinstance(data["attributes"], dict):
        for k, v in data["attributes"].items():
            out[str(k)] = from_python(v)
    for k, v in data.items():
        if k not in ("variables", "attributes"):
            out[str(k)] = from_python(v)
    return out
