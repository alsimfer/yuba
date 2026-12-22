"""Semantic link inference, Network view hierarchy, Internet node, and persistent user links/layout."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yuba.evaluator import EvaluatedInstance, EvaluationResult
from yuba.paths import package_dir
from yuba.values import TValue, to_string

INTERNET_NODE_ID = "__internet__"
RULES_DIR = package_dir() / "rules"


@dataclass
class SemanticResult:
    edges: list[dict[str, Any]] = field(default_factory=list)
    has_internet: bool = False
    network_groups: dict[str, dict[str, str]] = field(default_factory=dict)  # addr -> {region, vpc, vpc_label, tier, category}
    categories: dict[str, str] = field(default_factory=dict)  # addr -> category
    link_conflicts: list[dict[str, Any]] = field(default_factory=list)
    moved_link_updates: list[dict[str, str]] = field(default_factory=list)


def load_rules(root_dir: Path) -> dict[str, Any]:
    """Load built-in AWS rules merged with optional user `yuba.rules.json` (malformed entries are skipped)."""
    builtin_path = RULES_DIR / "aws.json"
    base: dict[str, Any] = json.loads(builtin_path.read_text(encoding="utf-8"))
    user_path = root_dir / "yuba.rules.json"
    if not user_path.is_file():
        return base
    try:
        user = json.loads(user_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(user, dict):
        return base
    if isinstance(user.get("categories"), dict):
        for cat, types in user["categories"].items():
            if isinstance(types, list):
                base.setdefault("categories", {}).setdefault(str(cat), []).extend(t for t in types if isinstance(t, str))
    if isinstance(user.get("rules"), list):
        base.setdefault("rules", []).extend(_valid_rule(r) for r in user["rules"] if _valid_rule(r) is not None)
    if isinstance(user.get("literal_targets"), dict):
        for rtype, attrs in user["literal_targets"].items():
            if isinstance(attrs, list):
                base.setdefault("literal_targets", {})[str(rtype)] = [a for a in attrs if isinstance(a, str)]
    return base


def _valid_rule(rule: Any) -> dict[str, Any] | None:
    if not isinstance(rule, dict):
        return None
    out = dict(rule)
    for key in ("source_types", "target_types", "attrs"):
        val = out.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            out[key] = [val]
        elif isinstance(val, list):
            out[key] = [v for v in val if isinstance(v, str)]
        else:
            return None
    return out


def build_moved_map(moved: list[dict[str, str]]) -> dict[str, str]:
    """Resolve transitive `moved` chains between the declared addresses: a -> b, b -> c yields a -> c."""
    direct = _direct_moves(moved)
    return {src: resolve_moved_address(src, direct) for src in direct}


def _direct_moves(moved: list[dict[str, str]]) -> dict[str, str]:
    return {
        str(m["from"]): str(m["to"])
        for m in moved
        if isinstance(m, dict) and m.get("from") and m.get("to") and m["from"] != m["to"]
    }


def _move_once(addr: str, direct: dict[str, str]) -> str | None:
    if addr in direct:
        return direct[addr]
    # `moved` on a module or a whole resource also moves everything below it:
    # module.a -> module.b moves module.a.aws_x.y; aws_x.a -> aws_x.b moves aws_x.a["k"].
    best = ""
    for frm in direct:
        if len(frm) > len(best) and len(addr) > len(frm) and addr.startswith(frm) and addr[len(frm)] in ".[":
            best = frm
    if best:
        return direct[best] + addr[len(best) :]
    return None


def resolve_moved_address(addr: str, moved: dict[str, str] | list[dict[str, str]]) -> str:
    """Follow `moved` blocks for one address, including module and whole-resource moves and chains."""
    direct = moved if isinstance(moved, dict) else _direct_moves(moved)
    if not direct:
        return addr
    cur = addr
    seen = {cur}
    while True:
        nxt = _move_once(cur, direct)
        if nxt is None or nxt in seen:
            return cur
        seen.add(nxt)
        cur = nxt


def _atomic_write_json(path: Path, payload: Any) -> Path:
    """Write JSON next to the target and rename it into place, so a crash never leaves a half-written file."""
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            os.chmod(tmp_name, path.stat().st_mode & 0o777)
        else:
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


_LINK_TEXT_FIELDS = ("id", "kind", "label", "note")


def normalize_user_links(links: Any) -> list[dict[str, Any]]:
    """Keep only well-formed links: objects with non-empty string `source` and `target`."""
    if not isinstance(links, list):
        raise ValueError("links must be a list")
    out: list[dict[str, Any]] = []
    for i, link in enumerate(links):
        if not isinstance(link, dict):
            raise ValueError(f"link {i} must be an object")
        src, tgt = link.get("source"), link.get("target")
        if not isinstance(src, str) or not src or not isinstance(tgt, str) or not tgt:
            raise ValueError(f"link {i} needs string 'source' and 'target'")
        item: dict[str, Any] = {"source": src, "target": tgt}
        for key in _LINK_TEXT_FIELDS:
            val = link.get(key)
            if val is not None:
                if not isinstance(val, str):
                    raise ValueError(f"link {i}: '{key}' must be a string")
                item[key] = val
        out.append(item)
    return out


_SLOTS = ("top", "center", "bottom")


def normalize_user_layout(layout: Any, *, strict: bool = True) -> dict[str, Any]:
    """Validate a layout document: `constraints` {id: {slot?, leftOf?}} and `pins` {id: {x, y}}.

    strict=True raises ValueError on the first bad entry (API input); strict=False drops bad entries
    (hand-edited files), so one typo never discards a whole saved layout.
    """

    def bad(msg: str) -> None:
        if strict:
            raise ValueError(msg)

    if not isinstance(layout, dict):
        raise ValueError("layout must be an object")
    raw_c = layout.get("constraints", {})
    raw_p = layout.get("pins", {})
    if not isinstance(raw_c, dict):
        bad("layout 'constraints' must be an object")
        raw_c = {}
    if not isinstance(raw_p, dict):
        bad("layout 'pins' must be an object")
        raw_p = {}
    constraints: dict[str, dict[str, str]] = {}
    for key, val in raw_c.items():
        if not isinstance(val, dict):
            bad(f"constraint for {key!r} must be an object")
            continue
        item: dict[str, str] = {}
        slot = val.get("slot")
        if slot is not None:
            if slot in _SLOTS:
                item["slot"] = slot
            else:
                bad(f"constraint for {key!r}: slot must be one of {', '.join(_SLOTS)}")
        left = val.get("leftOf")
        if left is not None:
            if isinstance(left, str) and left and left != key:
                item["leftOf"] = left
            else:
                bad(f"constraint for {key!r}: leftOf must name another item")
        if item:
            constraints[str(key)] = item
    pins: dict[str, dict[str, float]] = {}
    for key, val in raw_p.items():
        if isinstance(val, dict) and all(
            isinstance(val.get(a), (int, float)) and not isinstance(val.get(a), bool) for a in ("x", "y")
        ):
            pins[str(key)] = {"x": val["x"], "y": val["y"]}
        else:
            bad(f"pin for {key!r} must be {{x: number, y: number}}")
    return {"version": "1", "constraints": constraints, "pins": pins}


def load_user_links(root_dir: Path) -> list[dict[str, Any]]:
    path = root_dir / "yuba.links.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("links") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for link in raw:
        if not isinstance(link, dict) or not isinstance(link.get("source"), str) or not isinstance(link.get("target"), str):
            continue
        out.append({k: v for k, v in link.items() if k in ("source", "target") or (k in _LINK_TEXT_FIELDS and isinstance(v, str))})
    return out


def save_user_links(root_dir: Path, links: list[dict[str, Any]]) -> Path:
    payload = {"version": "1", "links": normalize_user_links(links)}
    return _atomic_write_json(root_dir / "yuba.links.json", payload)


def _empty_layout() -> dict[str, Any]:
    return {"version": "1", "constraints": {}, "pins": {}}


def load_user_layout(root_dir: Path, moved: list[dict[str, str]] | None = None) -> dict[str, Any]:
    path = root_dir / "yuba.layout.json"
    if not path.is_file():
        return _empty_layout()
    try:
        result = normalize_user_layout(json.loads(path.read_text(encoding="utf-8")), strict=False)
    except (OSError, ValueError):
        return _empty_layout()
    direct = _direct_moves(moved or [])
    if direct:
        result = _apply_moved_to_layout_data(result, direct)
    return result


def _apply_moved_to_layout_data(data: dict[str, Any], direct: dict[str, str]) -> dict[str, Any]:
    """Rewrite layout keys that name moved resources or modules (group ids `mod:<path>` included)."""

    def mv(key: str) -> str:
        if key.startswith("mod:"):
            return "mod:" + resolve_moved_address(key[4:], direct) if key != "mod:" else key
        return resolve_moved_address(key, direct)

    out = dict(data)
    new_c: dict[str, Any] = {}
    for k, v in data.get("constraints", {}).items():
        nv = dict(v)
        if isinstance(nv.get("leftOf"), str):
            nv["leftOf"] = mv(nv["leftOf"])
        new_c[mv(k)] = nv
    out["constraints"] = new_c
    out["pins"] = {mv(k): v for k, v in data.get("pins", {}).items()}
    return out


def save_user_layout(root_dir: Path, layout: dict[str, Any]) -> Path:
    return _atomic_write_json(root_dir / "yuba.layout.json", normalize_user_layout(layout))


def _attr_values(inst: EvaluatedInstance, attr_path: str) -> list[TValue]:
    """Fetch attribute or nested-block attribute values (e.g. 'vpc_config.subnet_ids')."""
    if "." not in attr_path:
        tv = inst.attributes.get(attr_path)
        return [tv] if tv is not None else []
    btype, sub = attr_path.split(".", 1)
    out: list[TValue] = []
    for nb in inst.nested_blocks.get(btype, []):
        if sub in nb:
            out.append(nb[sub])
    return out


def _extract_resource_refs(tv: TValue, valid_addrs: set[str]) -> list[str]:
    """Sorted: callers take the first match, which must not depend on set order."""
    return sorted(r for r in tv.all_refs() if r in valid_addrs)


def _extract_strings(tv: TValue) -> list[str]:
    if tv.unknown or tv.sensitive or tv.val is None:
        return []
    if tv.is_string:
        return [str(tv.val)]
    if tv.is_list:
        out: list[str] = []
        for it in tv.val:
            out.extend(_extract_strings(it))
        return out
    return []


def _format_port_proto(proto_tv: TValue | None, from_tv: TValue | None, to_tv: TValue | None) -> str:
    proto = "all"
    if proto_tv is not None and not proto_tv.unknown and proto_tv.val is not None:
        p = str(to_string(proto_tv).val).lower()
        proto = "all" if p in ("-1", "all") else p
    fp = int(from_tv.val) if (from_tv is not None and from_tv.is_number) else None
    tp = int(to_tv.val) if (to_tv is not None and to_tv.is_number) else None
    if proto == "all" or (fp is None and tp is None):
        return proto
    if fp == tp or tp is None:
        return f"{proto}/{fp}"
    if fp == 0 and tp == 65535:
        return f"{proto}/all"
    return f"{proto}/{fp}-{tp}"


def _is_internet_cidr(cidrs: list[str]) -> bool:
    return any(c.strip() in ("0.0.0.0/0", "::/0") for c in cidrs)


def _infer_subnet_tier(inst: EvaluatedInstance, igw_routed_subnets: set[str]) -> str:
    if inst.address in igw_routed_subnets:
        return "Public Subnets"
    pub = inst.attributes.get("map_public_ip_on_launch")
    if pub is not None and pub.is_bool and pub.val:
        return "Public Subnets"
    haystack = " ".join([inst.name, inst.address, *inst.tags.values()]).lower()
    if any(k in haystack for k in ("public", "pub-", "_pub", "dmz", "ingress")):
        return "Public Subnets"
    if any(k in haystack for k in ("transit", "tgw")):
        return "Transit Subnets"
    if any(k in haystack for k in ("data", "db", "rds", "cache", "isolated", "intra")):
        return "Data Subnets"
    return "Private Subnets"


_CATEGORY_PREFIXES: tuple[tuple[str, str], ...] = (
    # Security (before aws_vpc_ so aws_vpc_security_group_* stays Security)
    ("aws_vpc_security_group_", "Security"),
    ("aws_security_group", "Security"),
    ("aws_kms_", "Security"),
    ("aws_secretsmanager_", "Security"),
    ("aws_acm_", "Security"),
    ("aws_waf", "Security"),
    ("aws_guardduty_", "Security"),
    ("aws_shield_", "Security"),
    ("aws_macie", "Security"),
    ("aws_inspector", "Security"),
    ("aws_key_pair", "Security"),
    ("aws_ssm_parameter", "Security"),
    ("random_password", "Security"),
    ("tls_", "Security"),
    # Identity & IAM
    ("aws_iam_", "Identity & IAM"),
    ("aws_ssoadmin_", "Identity & IAM"),
    ("aws_ram_", "Identity & IAM"),
    ("aws_organizations_", "Identity & IAM"),
    # Storage & Artifacts (S3, EFS, EBS, ECR, CodeArtifact, Backup, DLM)
    ("aws_s3_", "Storage"),
    ("aws_efs_", "Storage"),
    ("aws_ebs_", "Storage"),
    ("aws_ecr_", "Storage"),
    ("aws_codeartifact_", "Storage"),
    ("aws_backup_", "Storage"),
    ("aws_dlm_", "Storage"),
    ("aws_fsx_", "Storage"),
    # Compute
    ("aws_eks_", "Compute"),
    ("aws_ecs_", "Compute"),
    ("aws_lambda_", "Compute"),
    ("aws_autoscaling_", "Compute"),
    ("aws_batch_", "Compute"),
    ("aws_instance", "Compute"),
    ("aws_launch_template", "Compute"),
    # Databases
    ("aws_db_", "Databases"),
    ("aws_rds_", "Databases"),
    ("aws_elasticache_", "Databases"),
    ("aws_dynamodb_", "Databases"),
    ("aws_docdb_", "Databases"),
    ("aws_redshift_", "Databases"),
    ("aws_opensearch_", "Databases"),
    ("aws_neptune_", "Databases"),
    # Messaging & Events (before aws_cloudwatch_ so event rules stay Messaging)
    ("aws_cloudwatch_event_", "Messaging & Events"),
    ("aws_sqs_", "Messaging & Events"),
    ("aws_sns_", "Messaging & Events"),
    ("aws_ses", "Messaging & Events"),
    ("aws_kinesis_", "Messaging & Events"),
    ("aws_msk_", "Messaging & Events"),
    ("aws_scheduler_", "Messaging & Events"),
    ("aws_pipes_", "Messaging & Events"),
    # Observability
    ("aws_cloudwatch_", "Observability"),
    ("aws_cloudtrail", "Observability"),
    ("aws_xray_", "Observability"),
    ("aws_prometheus_", "Observability"),
    ("aws_grafana_", "Observability"),
    ("aws_config_", "Observability"),
    # Networking
    ("aws_vpc_", "Networking"),
    ("aws_ec2_transit_gateway", "Networking"),
    ("aws_vpn_", "Networking"),
    ("aws_customer_gateway", "Networking"),
    ("aws_route53", "Networking"),
    ("aws_route_", "Networking"),
    ("aws_lb_", "Networking"),
    ("aws_alb_", "Networking"),
    ("aws_api_gateway", "Networking"),
    ("aws_apigatewayv2_", "Networking"),
    ("aws_cloudfront_", "Networking"),
    ("aws_dx_", "Networking"),
    ("aws_network_", "Networking"),
    ("aws_globalaccelerator_", "Networking"),
)


def _infer_category_from_prefix(resource_type: str) -> str:
    for prefix, cat in _CATEGORY_PREFIXES:
        if resource_type.startswith(prefix):
            return cat
    return "Other"


def _extract_placeholder_module_refs(tv: TValue, placeholder_mods: set[str]) -> list[tuple[str, str]]:
    """Find (module_path, output_name) references to offline placeholder modules inside a TValue."""
    if not placeholder_mods:
        return []
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _visit(v: TValue) -> None:
        if v.unknown_ref is not None:
            ref_addr = v.unknown_ref[0]
            if ".output." in ref_addr:
                mod_path, out_name = ref_addr.rsplit(".output.", 1)
                if mod_path in placeholder_mods:
                    pair = (mod_path, out_name)
                    if pair not in seen:
                        seen.add(pair)
                        found.append(pair)
        if isinstance(v.val, tuple):
            for it in v.val:
                _visit(it)
        elif isinstance(v.val, dict):
            for it in v.val.values():
                _visit(it)

    _visit(tv)
    return found


def _infer_tier_from_output_name(output_name: str) -> str:
    low = output_name.lower()
    if any(k in low for k in ("public", "pub_", "pub-", "dmz", "ingress")):
        return "Public Subnets"
    if any(k in low for k in ("transit", "tgw")):
        return "Transit Subnets"
    if any(k in low for k in ("data", "db", "rds", "cache", "elasticache", "isolated", "intra")):
        return "Data Subnets"
    return "Private Subnets"


def _is_global_aws_type(resource_type: str) -> bool:
    return (
        resource_type.startswith("aws_iam_")
        or resource_type.startswith("aws_route53")
        or resource_type.startswith("aws_cloudfront_")
        or resource_type.startswith("aws_organizations_")
    )


def analyze_semantics(ev: EvaluationResult) -> SemanticResult:
    """Compute semantic links, Internet node, Network hierarchy, and reconcile user links."""
    rules_doc = load_rules(ev.root_dir)
    res = SemanticResult()
    instances = ev.instances
    valid_addrs = set(instances.keys())

    # 1. Build category lookup (exact match from rules first, then AWS prefix fallback)
    type_to_cat: dict[str, str] = {}
    for cat, rtypes in rules_doc.get("categories", {}).items():
        for rt in rtypes:
            type_to_cat[rt] = cat
    for addr, inst in instances.items():
        res.categories[addr] = type_to_cat.get(inst.resource_type) or _infer_category_from_prefix(inst.resource_type)

    # 2. Index literal target names for fallback literal matching
    # literal_index[(rtype, literal_str)] -> list[addr]
    literal_index: dict[tuple[str, str], list[str]] = {}
    for addr, inst in instances.items():
        attr_names = rules_doc.get("literal_targets", {}).get(inst.resource_type, [])
        for aname in attr_names:
            tv = inst.attributes.get(aname)
            if tv is not None and tv.is_string and not tv.sensitive and tv.val:
                literal_index.setdefault((inst.resource_type, str(tv.val)), []).append(addr)

    seen_edges: set[tuple[str, str, str, str]] = set()

    def _add_edge(
        source: str,
        target: str,
        kind: str,
        label: str,
        *,
        rule_id: str = "",
        ambiguous: bool = False,
        note: str = "",
        custom_id: str = "",
    ) -> None:
        if source == target:
            return
        key = (source, target, kind, label)
        if key in seen_edges:
            return
        seen_edges.add(key)
        eid = custom_id or f"sem:{kind}:{source}->{target}:{len(res.edges)}"
        edge: dict[str, Any] = {
            "id": eid,
            "source": source,
            "target": target,
            "kind": kind,
            "label": label,
        }
        if rule_id:
            edge["ruleId"] = rule_id
        if ambiguous:
            edge["ambiguous"] = True
        if note:
            edge["note"] = note
        res.edges.append(edge)

    # 3. Apply declarative semantic rules
    for rule in rules_doc.get("rules", []):
        rule_id = rule.get("id", "")
        kind = rule.get("kind", "semantic")
        label = rule.get("label", kind)
        src_types = set(rule.get("source_types", ["*"]))
        tgt_types = set(rule.get("target_types", ["*"]))
        attr_list = rule.get("attrs", [])

        for addr, inst in instances.items():
            if "*" not in src_types and inst.resource_type not in src_types:
                continue
            for attr_path in attr_list:
                for tv in _attr_values(inst, attr_path):
                    # Direct value-flow refs
                    matched_via_ref = False
                    for ref_addr in _extract_resource_refs(tv, valid_addrs):
                        ref_inst = instances[ref_addr]
                        if "*" in tgt_types or ref_inst.resource_type in tgt_types:
                            _add_edge(addr, ref_addr, kind, label, rule_id=rule_id)
                            matched_via_ref = True
                    # Literal string fallback matching (e.g. bucket = "my-logs", role = "app-role")
                    if not matched_via_ref:
                        for s in _extract_strings(tv):
                            candidates: list[str] = []
                            for tt in tgt_types:
                                candidates.extend(literal_index.get((tt, s), []))
                            if candidates:
                                amb = len(candidates) > 1
                                note = f"Matched literal '{s}' ({len(candidates)} candidates)" if amb else f"Matched literal '{s}'"
                                for caddr in sorted(set(candidates)):
                                    _add_edge(addr, caddr, kind, label, rule_id=rule_id, ambiguous=amb, note=note)

    # 4. Security Group & Internet traffic inference
    for addr, inst in instances.items():
        rt = inst.resource_type

        # Inline ingress / egress blocks on aws_security_group
        if rt == "aws_security_group":
            for direction in ("ingress", "egress"):
                for nb in inst.nested_blocks.get(direction, []):
                    lbl = _format_port_proto(nb.get("protocol"), nb.get("from_port"), nb.get("to_port"))
                    cidrs = _extract_strings(nb.get("cidr_blocks", TValue())) + _extract_strings(
                        nb.get("ipv6_cidr_blocks", TValue())
                    )
                    if _is_internet_cidr(cidrs):
                        res.has_internet = True
                        if direction == "ingress":
                            _add_edge(INTERNET_NODE_ID, addr, "traffic", f"in {lbl}", rule_id="aws-sg-internet-in")
                        else:
                            _add_edge(addr, INTERNET_NODE_ID, "traffic", f"out {lbl}", rule_id="aws-sg-internet-out")
                    sg_tv = nb.get("security_groups")
                    if sg_tv is not None:
                        for ref_sg in _extract_resource_refs(sg_tv, valid_addrs):
                            if instances[ref_sg].resource_type == "aws_security_group":
                                if direction == "ingress":
                                    _add_edge(ref_sg, addr, "traffic", lbl, rule_id="aws-sg-inline-in")
                                else:
                                    _add_edge(addr, ref_sg, "traffic", lbl, rule_id="aws-sg-inline-out")

        # Standalone SG rules (aws_security_group_rule, aws_vpc_security_group_ingress_rule, aws_vpc_security_group_egress_rule)
        elif rt in ("aws_security_group_rule", "aws_vpc_security_group_ingress_rule", "aws_vpc_security_group_egress_rule"):
            sg_refs = _extract_resource_refs(inst.attributes.get("security_group_id", TValue()), valid_addrs)
            direction = "ingress"
            if rt == "aws_vpc_security_group_egress_rule":
                direction = "egress"
            elif rt == "aws_security_group_rule":
                t_tv = inst.attributes.get("type")
                if t_tv and t_tv.is_string and str(t_tv.val).lower() == "egress":
                    direction = "egress"
            proto_tv = inst.attributes.get("ip_protocol") or inst.attributes.get("protocol")
            lbl = _format_port_proto(proto_tv, inst.attributes.get("from_port"), inst.attributes.get("to_port"))

            rule_cidrs: list[str] = []
            for cname in ("cidr_ipv4", "cidr_ipv6", "cidr_blocks", "ipv6_cidr_blocks"):
                if cname in inst.attributes:
                    rule_cidrs.extend(_extract_strings(inst.attributes[cname]))
            if _is_internet_cidr(rule_cidrs):
                res.has_internet = True
                for sg in sg_refs:
                    if direction == "ingress":
                        _add_edge(INTERNET_NODE_ID, sg, "traffic", f"in {lbl}", rule_id="aws-sg-rule-internet")
                    else:
                        _add_edge(sg, INTERNET_NODE_ID, "traffic", f"out {lbl}", rule_id="aws-sg-rule-internet")

            peer_tv = inst.attributes.get("referenced_security_group_id") or inst.attributes.get("source_security_group_id")
            if peer_tv is not None:
                for peer_sg in _extract_resource_refs(peer_tv, valid_addrs):
                    for sg in sg_refs:
                        if direction == "ingress":
                            _add_edge(peer_sg, sg, "traffic", lbl, rule_id="aws-sg-rule-peer")
                        else:
                            _add_edge(sg, peer_sg, "traffic", lbl, rule_id="aws-sg-rule-peer")

        # Internet-facing Load Balancers & CloudFront
        elif rt in ("aws_lb", "aws_alb"):
            internal_tv = inst.attributes.get("internal")
            if internal_tv is None or (internal_tv.is_bool and not internal_tv.val):
                res.has_internet = True
                _add_edge(INTERNET_NODE_ID, addr, "traffic", "HTTPS/HTTP", rule_id="aws-public-lb")
        elif rt == "aws_cloudfront_distribution":
            res.has_internet = True
            _add_edge(INTERNET_NODE_ID, addr, "traffic", "CDN", rule_id="aws-cloudfront-internet")
        elif rt == "aws_internet_gateway":
            res.has_internet = True
            _add_edge(INTERNET_NODE_ID, addr, "routing", "IGW", rule_id="aws-igw-internet")

    # 5. Build Network view hierarchy (Region -> VPC -> Subnet Tier -> Category)
    # First discover which route tables point to an IGW, and which subnets associate with them
    igw_route_tables: set[str] = set()
    for inst in instances.values():
        if inst.resource_type == "aws_route":
            gw_refs = _extract_resource_refs(inst.attributes.get("gateway_id", TValue()), valid_addrs)
            if any(instances[g].resource_type == "aws_internet_gateway" for g in gw_refs):
                for rt_ref in _extract_resource_refs(inst.attributes.get("route_table_id", TValue()), valid_addrs):
                    igw_route_tables.add(rt_ref)
        elif inst.resource_type == "aws_route_table":
            for nb in inst.nested_blocks.get("route", []):
                gw_refs = _extract_resource_refs(nb.get("gateway_id", TValue()), valid_addrs)
                if any(instances[g].resource_type == "aws_internet_gateway" for g in gw_refs):
                    igw_route_tables.add(inst.address)

    igw_routed_subnets: set[str] = set()
    for inst in instances.values():
        if inst.resource_type == "aws_route_table_association":
            rt_refs = _extract_resource_refs(inst.attributes.get("route_table_id", TValue()), valid_addrs)
            if not igw_route_tables.isdisjoint(rt_refs):
                igw_routed_subnets.update(
                    _extract_resource_refs(inst.attributes.get("subnet_id", TValue()), valid_addrs)
                )

    # Map subnets -> VPC and subnet tier
    subnet_to_vpc: dict[str, str] = {}
    subnet_tier: dict[str, str] = {}
    for addr, inst in instances.items():
        if inst.resource_type == "aws_subnet":
            subnet_tier[addr] = _infer_subnet_tier(inst, igw_routed_subnets)
            for v in _extract_resource_refs(inst.attributes.get("vpc_id", TValue()), valid_addrs):
                if instances[v].resource_type == "aws_vpc":
                    subnet_to_vpc[addr] = v
                    break

    placeholder_mods = {m.path for m in ev.modules.values() if m.is_placeholder and m.path}

    # Map subnet groups / security groups -> VPC & subnets (including offline placeholder modules)
    sg_to_vpc: dict[str, str] = {}
    sgroup_to_subnets: dict[str, list[str]] = {}
    sgroup_to_remote: dict[str, tuple[str, str]] = {}  # addr -> (vpc_mod_path, tier)
    for addr, inst in instances.items():
        if inst.resource_type == "aws_security_group":
            vpc_tv = inst.attributes.get("vpc_id", TValue())
            for v in _extract_resource_refs(vpc_tv, valid_addrs):
                if instances[v].resource_type == "aws_vpc":
                    sg_to_vpc[addr] = v
                    break
            if addr not in sg_to_vpc:
                for mod_path, _out in _extract_placeholder_module_refs(vpc_tv, placeholder_mods):
                    sg_to_vpc[addr] = mod_path
                    break
        elif inst.resource_type in ("aws_db_subnet_group", "aws_elasticache_subnet_group"):
            sub_tv = inst.attributes.get("subnet_ids", TValue())
            subs = [
                s
                for s in _extract_resource_refs(sub_tv, valid_addrs)
                if instances[s].resource_type == "aws_subnet"
            ]
            sgroup_to_subnets[addr] = subs
            if not subs:
                for mod_path, out_name in _extract_placeholder_module_refs(sub_tv, placeholder_mods):
                    sgroup_to_remote[addr] = (mod_path, _infer_tier_from_output_name(out_name))
                    break

    for addr, inst in instances.items():
        cat = res.categories[addr]
        region = "global" if _is_global_aws_type(inst.resource_type) else (inst.region or "default")
        vpc_addr = ""
        tier = ""

        if inst.resource_type == "aws_vpc":
            vpc_addr = addr
            tier = "VPC Core"
        elif inst.resource_type == "aws_subnet":
            vpc_addr = subnet_to_vpc.get(addr, "")
            if not vpc_addr:
                for mod_path, _out in _extract_placeholder_module_refs(inst.attributes.get("vpc_id", TValue()), placeholder_mods):
                    vpc_addr = mod_path
                    break
            tier = subnet_tier.get(addr, "Private Subnets")
        else:
            # Check direct subnets
            attached_subnets: list[str] = []
            remote_subnet: tuple[str, str] | None = None
            for ap in ("subnet_id", "subnet_ids", "vpc_zone_identifier", "vpc_config.subnet_ids"):
                for tv in _attr_values(inst, ap):
                    for s in _extract_resource_refs(tv, valid_addrs):
                        if instances[s].resource_type == "aws_subnet":
                            attached_subnets.append(s)
                    if not attached_subnets and remote_subnet is None:
                        for mod_path, out_name in _extract_placeholder_module_refs(tv, placeholder_mods):
                            remote_subnet = (mod_path, _infer_tier_from_output_name(out_name))
                            break
            # Check db/cache subnet groups
            if not attached_subnets and remote_subnet is None:
                for ap in ("db_subnet_group_name", "subnet_group_name"):
                    for tv in _attr_values(inst, ap):
                        for sg_addr in _extract_resource_refs(tv, valid_addrs):
                            attached_subnets.extend(sgroup_to_subnets.get(sg_addr, []))
                            if not attached_subnets and sg_addr in sgroup_to_remote and remote_subnet is None:
                                remote_subnet = sgroup_to_remote[sg_addr]

            if attached_subnets:
                first_sub = sorted(attached_subnets)[0]
                tier = subnet_tier.get(first_sub, "Private Subnets")
                vpc_addr = subnet_to_vpc.get(first_sub, "")
            elif remote_subnet is not None:
                vpc_addr, tier = remote_subnet
            else:
                # Check direct vpc_id (concrete aws_vpc or offline placeholder module)
                for tv in _attr_values(inst, "vpc_id"):
                    for v in _extract_resource_refs(tv, valid_addrs):
                        if instances[v].resource_type == "aws_vpc":
                            vpc_addr = v
                            break
                    if not vpc_addr:
                        for mod_path, _out in _extract_placeholder_module_refs(tv, placeholder_mods):
                            vpc_addr = mod_path
                            break
                # Check security group -> vpc
                if not vpc_addr:
                    for ap in ("security_groups", "vpc_security_group_ids", "security_group_ids", "security_group_id"):
                        for tv in _attr_values(inst, ap):
                            for sg in _extract_resource_refs(tv, valid_addrs):
                                if sg in sg_to_vpc:
                                    vpc_addr = sg_to_vpc[sg]
                                    break
                        if vpc_addr:
                            break
                if vpc_addr:
                    tier = "Other — not in a subnet" if cat == "Other" else f"Other {cat.lower()} — not in a subnet"
                else:
                    tier = "Account / Regional"

        vpc_label = ""
        if vpc_addr and vpc_addr in instances:
            vi = instances[vpc_addr]
            cidr_tv = vi.attributes.get("cidr_block")
            cidr = f" ({cidr_tv.val})" if (cidr_tv and cidr_tv.is_string) else ""
            vpc_label = f"{vi.tags.get('Name') or vi.name}{cidr}"
        elif vpc_addr and vpc_addr in placeholder_mods:
            vpc_label = f"{vpc_addr} (remote)"

        res.network_groups[addr] = {
            "region": region,
            "vpc": vpc_addr or "__no_vpc__",
            "vpcLabel": vpc_label or ("Global Services" if region == "global" else "Regional / Outside VPC"),
            "tier": tier,
            "category": cat,
        }

    # 6. Load & reconcile persistent user links (`yuba.links.json`) with `moved` tracking
    direct = _direct_moves(ev.moved)
    user_links = load_user_links(ev.root_dir)
    for link in user_links:
        orig_src = str(link.get("source", ""))
        orig_tgt = str(link.get("target", ""))
        src = resolve_moved_address(orig_src, direct)
        tgt = resolve_moved_address(orig_tgt, direct)
        if src != orig_src or tgt != orig_tgt:
            res.moved_link_updates.append({"id": str(link.get("id", "")), "from": f"{orig_src}->{orig_tgt}", "to": f"{src}->{tgt}"})
        missing: list[str] = []
        if src != INTERNET_NODE_ID and src not in valid_addrs:
            missing.append(src)
        if tgt != INTERNET_NODE_ID and tgt not in valid_addrs:
            missing.append(tgt)
        if missing:
            res.link_conflicts.append(
                {
                    "link": link,
                    "resolvedSource": src,
                    "resolvedTarget": tgt,
                    "missing": missing,
                    "reason": f"Missing endpoint(s): {', '.join(missing)}",
                }
            )
            continue
        if src == INTERNET_NODE_ID or tgt == INTERNET_NODE_ID:
            res.has_internet = True
        _add_edge(
            src,
            tgt,
            str(link.get("kind") or "custom"),
            str(link.get("label") or "custom link"),
            note=str(link.get("note") or ""),
            custom_id=str(link.get("id") or ""),
        )

    return res
