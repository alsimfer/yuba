"""Versioned Yuba graph schema, payload builder, and JSON Schema validator."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import jsonschema

from yuba.evaluator import EvaluatedInstance, EvaluationResult, type_secret_attrs
from yuba.redact import REDACTED, Redactor, redact_text, redact_value
from yuba.semantic import (
    INTERNET_NODE_ID,
    SemanticResult,
    analyze_semantics,
    load_user_layout,
    load_user_links,
)
from yuba.values import TValue, to_string

GRAPH_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["schemaVersion", "meta", "nodes", "modules", "edges", "diagnostics"],
    "properties": {
        "schemaVersion": {"type": "string", "const": "1.0"},
        "meta": {
            "type": "object",
            "required": ["rootName", "counts"],
            "properties": {
                "rootName": {"type": "string"},
                "generatedAt": {"type": "string"},
                "counts": {"type": "object"},
            },
        },
        "nodes": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "label", "mode", "resourceType", "modulePath"],
                "properties": {
                    "id": {"type": "string"},
                    "label": {"type": "string"},
                    "mode": {"type": "string", "enum": ["managed", "data", "internet"]},
                    "resourceType": {"type": "string"},
                    "modulePath": {"type": "string"},
                },
            },
        },
        "modules": {"type": "array"},
        "edges": {
            "type": "object",
            "required": ["valueFlow", "ordering", "semantic"],
            "properties": {
                "valueFlow": {"type": "array"},
                "ordering": {"type": "array"},
                "semantic": {"type": "array"},
            },
        },
        "moved": {"type": "array"},
        "linkConflicts": {"type": "array"},
        "layout": {"type": "object"},
        "userLinks": {"type": "array"},
        "diagnostics": {"type": "array"},
    },
}


def _short_label(name: str, index_key: int | str | None, tags: dict[str, str]) -> str:
    tag_name = tags.get("Name")
    if tag_name and len(tag_name) <= 42 and REDACTED not in tag_name:
        return tag_name
    if index_key is None:
        return name
    return f"{name}[{index_key}]"


def _scrub_attributes(inst: EvaluatedInstance, redactor: Redactor) -> tuple[dict[str, Any], list[str]]:
    """Attributes and nested blocks without secrets, plus the paths of what was hidden (`user_data.*` = a part)."""
    forced = type_secret_attrs(inst)
    attrs: dict[str, Any] = {}
    hidden: set[str] = set()

    def _hide(path: str, _original: Any) -> None:
        hidden.add(redact_text(path))

    for k, tv in sorted(inst.attributes.items()):
        attrs[k] = redactor.value(tv, k, force=k in forced, path=k, on_redact=_hide)
    for btype, blist in sorted(inst.nested_blocks.items()):
        rows: list[Any] = []
        for nb in blist:
            if btype in forced:
                _hide(btype, None)
                rows.append(REDACTED)
                continue
            # Marked values hide one block attribute; names and patterns are judged on the whole row.
            marked = {k: tv.mark_sensitive() if tv.has_sensitive() else tv for k, tv in sorted(nb.items())}
            rows.append(redact_value(redactor.raw(TValue(val=marked)), path=btype, on_redact=_hide))
        attrs[btype] = rows
    return attrs, sorted(hidden)


def _scrub_tags(inst: EvaluatedInstance, redactor: Redactor) -> dict[str, str]:
    own = inst.attributes.get("tags") or inst.attributes.get("tags_all")
    known = own.val if own is not None and own.is_map else {}
    return {k: str(redactor.value(to_string(known.get(k, TValue(val=v))), k)) for k, v in inst.tags.items()}


def build_graph_payload(
    ev: EvaluationResult,
    sem: SemanticResult | None = None,
    *,
    validate: bool = False,
) -> dict[str, Any]:
    """Assemble the complete scrubbed JSON payload for the frontend / CLI."""
    if sem is None:
        sem = analyze_semantics(ev)

    nodes: list[dict[str, Any]] = []
    if sem.has_internet:
        nodes.append(
            {
                "id": INTERNET_NODE_ID,
                "label": "Internet (0.0.0.0/0)",
                "mode": "internet",
                "resourceType": "internet",
                "name": "internet",
                "modulePath": "",
                "provider": "internet",
                "providerAlias": "",
                "region": "global",
                "category": "Networking",
                "networkGroup": {
                    "region": "global",
                    "vpc": "__internet__",
                    "vpcLabel": "Internet",
                    "tier": "External",
                    "category": "Networking",
                },
                "file": "",
                "line": 0,
                "endLine": 0,
                "comment": "External internet traffic (0.0.0.0/0 or ::/0)",
                "tags": {},
                "lifecycle": {},
                "provisioners": [],
                "dependsOn": [],
                "unknownCount": False,
                "attributes": {"cidrs": ["0.0.0.0/0", "::/0"]},
                "sensitiveAttrs": [],
                "varRefs": [],
                "localRefs": [],
            }
        )

    for addr, inst in sorted(ev.instances.items()):
        scrubbed_attrs, sensitive_attrs = _scrub_attributes(inst, ev.redactor)
        tags = _scrub_tags(inst, ev.redactor)

        ng = sem.network_groups.get(
            addr,
            {
                "region": inst.region or "default",
                "vpc": "__no_vpc__",
                "vpcLabel": "Regional / Outside VPC",
                "tier": "Account / Regional",
                "category": sem.categories.get(addr, "Other"),
            },
        )
        nodes.append(
            {
                "id": addr,
                "label": _short_label(inst.name, inst.index_key, tags),
                "mode": inst.mode,
                "resourceType": inst.resource_type,
                "name": inst.name,
                "modulePath": inst.module_path,
                "provider": inst.provider,
                "providerAlias": inst.provider_alias,
                "region": inst.region or ng["region"],
                "category": sem.categories.get(addr, "Other"),
                "networkGroup": ng,
                "file": inst.file,
                "line": inst.line,
                "endLine": inst.end_line,
                "comment": inst.comment,
                "tags": tags,
                "lifecycle": inst.lifecycle,
                "provisioners": inst.provisioners,
                "dependsOn": inst.depends_on,
                "unknownCount": inst.unknown_count,
                "attributes": scrubbed_attrs,
                "sensitiveAttrs": sensitive_attrs,
                "varRefs": sorted(inst.var_refs),
                "localRefs": sorted(inst.local_refs),
            }
        )

    modules: list[dict[str, Any]] = []
    for mpath, m in sorted(ev.modules.items()):
        modules.append(
            {
                "path": mpath,
                "name": m.name,
                "parentPath": m.parent_path,
                "source": m.source,
                "sourceKind": m.source_kind,
                "version": m.version,
                "ref": m.ref,
                "commit": m.commit,
                "isPlaceholder": m.is_placeholder,
                "error": m.error,
                "comment": m.comment,
                "file": m.file,
                "line": m.line,
                "variables": m.variables,
                "locals": m.locals,
                "outputs": m.outputs,
            }
        )

    layout = load_user_layout(ev.root_dir, ev.moved)
    user_links = load_user_links(ev.root_dir)

    payload: dict[str, Any] = {
        "schemaVersion": "1.0",
        "meta": {
            "rootName": ev.root_dir.name,
            **({} if ev.deterministic else {"generatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}),
            "counts": {
                "nodes": len(nodes),
                "resources": sum(1 for n in nodes if n["mode"] == "managed"),
                "dataSources": sum(1 for n in nodes if n["mode"] == "data"),
                "modules": len(modules),
                "valueFlowEdges": len(ev.value_flow_edges),
                "orderingEdges": len(ev.ordering_edges),
                "semanticEdges": len(sem.edges),
                "diagnostics": len(ev.diagnostics),
            },
        },
        "nodes": nodes,
        "modules": modules,
        "edges": {
            "valueFlow": ev.value_flow_edges,
            "ordering": ev.ordering_edges,
            "semantic": sem.edges,
        },
        "moved": ev.moved,
        "linkConflicts": sem.link_conflicts,
        "layout": layout,
        "userLinks": user_links,
        "diagnostics": [d.to_dict() for d in ev.diagnostics],
    }
    payload = ev.redactor.payload(payload)
    if validate:
        validate_graph_payload(payload)
    return payload


def validate_graph_payload(payload: dict[str, Any]) -> None:
    jsonschema.validate(instance=payload, schema=GRAPH_SCHEMA)
