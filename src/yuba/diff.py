"""Compare two Terraform/OpenTofu versions and produce a color-coded diff graph."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from yuba.evaluator import Evaluator
from yuba.schema import build_graph_payload
from yuba.semantic import resolve_moved_address


def _attrs_fingerprint(node: dict[str, Any]) -> str:
    return json.dumps(
        {
            "resourceType": node.get("resourceType"),
            "attributes": node.get("attributes", {}),
            "tags": node.get("tags", {}),
            "lifecycle": node.get("lifecycle", {}),
        },
        sort_keys=True,
    )


def _changed_attr_keys(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    ba = before.get("attributes", {})
    aa = after.get("attributes", {})
    keys = sorted(set(ba.keys()) | set(aa.keys()))
    changed: list[str] = []
    for k in keys:
        if json.dumps(ba.get(k), sort_keys=True) != json.dumps(aa.get(k), sort_keys=True):
            changed.append(k)
    return changed


def diff_graphs(
    before_payload: dict[str, Any],
    after_payload: dict[str, Any],
    *,
    before_label: str = "before",
    after_label: str = "after",
) -> dict[str, Any]:
    """Merge two graph payloads into a single diff graph annotated with diffStatus."""
    before_nodes = {n["id"]: n for n in before_payload.get("nodes", [])}
    after_nodes = {n["id"]: n for n in after_payload.get("nodes", [])}

    # Resolve moved blocks declared in `after` (module and whole-resource moves cover every instance below them)
    moved_decl = after_payload.get("moved", [])
    moved_to_from: dict[str, str] = {}
    if moved_decl:
        for from_a in before_nodes:
            if from_a in after_nodes:
                continue
            to_a = resolve_moved_address(from_a, moved_decl)
            if to_a != from_a and to_a in after_nodes and to_a not in before_nodes and to_a not in moved_to_from:
                moved_to_from[to_a] = from_a
    consumed_before: set[str] = set(moved_to_from.values())

    merged_nodes: list[dict[str, Any]] = []
    counts = {"added": 0, "removed": 0, "changed": 0, "moved": 0, "unchanged": 0}

    for nid, anode in after_nodes.items():
        node_copy = dict(anode)
        if nid in moved_to_from:
            from_id = moved_to_from[nid]
            bnode = before_nodes[from_id]
            changed_keys = _changed_attr_keys(bnode, anode)
            node_copy["diffStatus"] = "moved"
            node_copy["diffDetail"] = {
                "movedFrom": from_id,
                "changedAttrs": changed_keys,
            }
            counts["moved"] += 1
        elif nid not in before_nodes:
            node_copy["diffStatus"] = "added"
            node_copy["diffDetail"] = {}
            counts["added"] += 1
        else:
            bnode = before_nodes[nid]
            if _attrs_fingerprint(bnode) != _attrs_fingerprint(anode):
                node_copy["diffStatus"] = "changed"
                node_copy["diffDetail"] = {"changedAttrs": _changed_attr_keys(bnode, anode)}
                counts["changed"] += 1
            else:
                node_copy["diffStatus"] = "unchanged"
                node_copy["diffDetail"] = {}
                counts["unchanged"] += 1
        merged_nodes.append(node_copy)

    # Append removed nodes (ghosted in red)
    for nid, bnode in before_nodes.items():
        if nid not in after_nodes and nid not in consumed_before:
            node_copy = dict(bnode)
            node_copy["diffStatus"] = "removed"
            node_copy["diffDetail"] = {}
            counts["removed"] += 1
            merged_nodes.append(node_copy)

    # Merge modules (union, preferring `after`)
    modules_by_path = {m["path"]: m for m in before_payload.get("modules", [])}
    for m in after_payload.get("modules", []):
        modules_by_path[m["path"]] = m

    # Merge edges, annotating added/removed edges
    merged_edges: dict[str, list[dict[str, Any]]] = {}
    for etype in ("valueFlow", "ordering", "semantic"):
        b_edges = {(e["source"], e["target"], e.get("kind", "")): e for e in before_payload.get("edges", {}).get(etype, [])}
        a_edges = {(e["source"], e["target"], e.get("kind", "")): e for e in after_payload.get("edges", {}).get(etype, [])}
        out_list: list[dict[str, Any]] = []
        for k, e in a_edges.items():
            ec = dict(e)
            ec["diffStatus"] = "unchanged" if k in b_edges else "added"
            out_list.append(ec)
        for k, e in b_edges.items():
            if k not in a_edges:
                ec = dict(e)
                ec["diffStatus"] = "removed"
                out_list.append(ec)
        merged_edges[etype] = out_list

    out = dict(after_payload)
    out["nodes"] = merged_nodes
    out["modules"] = list(modules_by_path.values())
    out["edges"] = merged_edges
    out["diffSummary"] = {
        "beforeLabel": before_label,
        "afterLabel": after_label,
        "counts": counts,
    }
    meta = dict(after_payload.get("meta", {}))
    meta_counts = dict(meta.get("counts", {}))
    meta_counts["nodes"] = len(merged_nodes)
    meta["counts"] = meta_counts
    out["meta"] = meta
    return out


def diff_paths(
    before_dir: Path,
    after_dir: Path,
    *,
    before_var_files: list[Path] | None = None,
    after_var_files: list[Path] | None = None,
    fetch: bool = False,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Evaluate two directories (or same directory with two tfvars) and diff them."""
    b_ev = Evaluator(before_dir, var_files=before_var_files, fetch=fetch, deterministic=deterministic).evaluate()
    a_ev = Evaluator(after_dir, var_files=after_var_files, fetch=fetch, deterministic=deterministic).evaluate()
    b_label = str(before_var_files[0].name) if (before_dir == after_dir and before_var_files) else before_dir.name
    a_label = str(after_var_files[0].name) if (before_dir == after_dir and after_var_files) else after_dir.name
    return diff_graphs(
        build_graph_payload(b_ev),
        build_graph_payload(a_ev),
        before_label=b_label,
        after_label=a_label,
    )


def diff_git_refs(
    repo_dir: Path,
    ref_a: str,
    ref_b: str,
    *,
    subdir: str = "",
    fetch: bool = False,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Compare two git refs of a repository using temporary git archive checkouts."""
    with tempfile.TemporaryDirectory(prefix="yuba-diff-") as tmp:
        dir_a = Path(tmp) / "a"
        dir_b = Path(tmp) / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        for ref, target in ((ref_a, dir_a), (ref_b, dir_b)):
            if not ref or ref.startswith("-"):
                raise ValueError(f"invalid git ref: {ref!r}")
            archive = subprocess.run(
                ["git", "-C", str(repo_dir), "archive", "--format=tar", f"{ref}^{{tree}}"],
                capture_output=True,
                check=True,
            )
            subprocess.run(["tar", "-x", "-C", str(target)], input=archive.stdout, check=True)
        path_a = (dir_a / subdir) if subdir else dir_a
        path_b = (dir_b / subdir) if subdir else dir_b
        b_ev = Evaluator(path_a, fetch=fetch, deterministic=deterministic).evaluate()
        a_ev = Evaluator(path_b, fetch=fetch, deterministic=deterministic).evaluate()
        return diff_graphs(
            build_graph_payload(b_ev),
            build_graph_payload(a_ev),
            before_label=ref_a,
            after_label=ref_b,
        )
