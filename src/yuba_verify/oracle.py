"""Real OpenTofu offline oracle runner and canonical comparator for Hard Bar 1."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yuba.evaluator import EvaluationResult, Evaluator
from yuba.loader import load_module_dir
from yuba.schema import build_graph_payload


@dataclass
class OracleComparison:
    case_name: str
    passed: bool
    resource_count: int
    output_count: int
    diffs: list[str]


def _find_tofu() -> str:
    tofu = shutil.which("tofu")
    if not tofu:
        raise RuntimeError("`tofu` binary not found in PATH. Install OpenTofu to run Hard Bar 1.")
    return tofu


def _assert_safe_config(config_dir: Path) -> None:
    """Reject configs with local-exec, external data sources, or remote providers before running tofu."""
    for p in config_dir.rglob("*"):
        if not p.is_file() or p.suffix not in (".tf", ".tofu", ".json"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r'\bprovisioner\s+"local-exec"', text) or re.search(r'\bdata\s+"external"', text):
            raise ValueError(f"Refusing to run tofu on unsafe config containing local-exec/external: {p}")


def _canonicalize_tofu_val(val: Any, sensitive: Any = False) -> Any:
    if sensitive is True:
        return {"__sensitive__": True}
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, float):
        if val.is_integer():
            return int(val)
        return round(val, 12)
    if isinstance(val, int) or isinstance(val, str):
        return val
    if isinstance(val, list):
        sens_list = sensitive if isinstance(sensitive, list) else []
        return [
            _canonicalize_tofu_val(x, sens_list[i] if i < len(sens_list) else False)
            for i, x in enumerate(val)
        ]
    if isinstance(val, dict):
        sens_dict = sensitive if isinstance(sensitive, dict) else {}
        return {
            str(k): _canonicalize_tofu_val(v, sens_dict.get(k, False))
            for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
        }
    return val


def _extract_tofu_resources(module_obj: dict[str, Any], out: dict[str, Any]) -> None:
    for res in module_obj.get("resources", []):
        addr = res["address"]
        vals = res.get("values", {})
        sens_vals = res.get("sensitive_values", {})
        inp_sens = sens_vals.get("input", False)
        out_sens = sens_vals.get("output", False)
        if res.get("type") == "terraform_data" and inp_sens is True:
            out_sens = True
        out[addr] = {
            "type": res.get("type"),
            "input": _canonicalize_tofu_val(vals.get("input"), sensitive=inp_sens),
            "output": _canonicalize_tofu_val(vals.get("output"), sensitive=out_sens),
        }
    for child in module_obj.get("child_modules", []):
        _extract_tofu_resources(child, out)


def _inject_var_local_outputs(work_dir: Path) -> list[str]:
    """Inject outputs for non-sensitive root locals/variables so tofu verifies internal expressions too."""
    cfg = load_module_dir(work_dir)
    lines: list[str] = []
    injected_names: list[str] = []
    for vname, vblock in sorted(cfg.variables.items()):
        if "sensitive" in vblock.attributes and vblock.attributes["sensitive"].raw.strip() == "true":
            continue
        oname = f"__yuba_verify_var_{vname}"
        lines.append(f'output "{oname}" {{ value = var.{vname} }}')
        injected_names.append(oname)
    # Only inject locals when none are sensitive-tainted (detected via keyword check)
    for lname, lattr in sorted(cfg.locals.items()):
        if "secret" in lname.lower() or "secret" in lattr.raw.lower() or "sensitive(" in lattr.raw:
            continue
        oname = f"__yuba_verify_local_{lname}"
        lines.append(f'output "{oname}" {{ value = local.{lname} }}')
        injected_names.append(oname)
    if lines:
        (work_dir / "__yuba_verify_injected.tofu").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return injected_names


def run_tofu_oracle(config_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run real offline `tofu init && tofu apply && tofu show -json` in an isolated copy."""
    tofu = _find_tofu()
    _assert_safe_config(config_dir)

    with tempfile.TemporaryDirectory(prefix="yuba-tofu-") as tmp:
        work = Path(tmp) / "cfg"
        shutil.copytree(config_dir, work)
        _inject_var_local_outputs(work)

        env_cmd = [tofu]
        for args in (
            ["init", "-input=false", "-no-color", "-backend=false"],
            ["apply", "-auto-approve", "-input=false", "-no-color"],
        ):
            proc = subprocess.run(
                [*env_cmd, *args],
                cwd=work,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"tofu {' '.join(args)} failed on {config_dir.name}:\n{proc.stderr}\n{proc.stdout}")

        show = subprocess.run(
            [*env_cmd, "show", "-json"],
            cwd=work,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        state = json.loads(show.stdout)

        # Also evaluate Yuba on the EXACT same work dir (with injected outputs)
        yuba_ev = Evaluator(work).evaluate()

        tofu_resources: dict[str, Any] = {}
        root_mod = state.get("values", {}).get("root_module", {})
        _extract_tofu_resources(root_mod, tofu_resources)

        tofu_outputs: dict[str, Any] = {}
        for oname, oobj in sorted(state.get("values", {}).get("outputs", {}).items()):
            is_sens = bool(oobj.get("sensitive", False))
            tofu_outputs[oname] = _canonicalize_tofu_val(oobj.get("value"), sensitive=is_sens)

        yuba_resources = _canonicalize_yuba_resources(yuba_ev)
        yuba_outputs = {
            k: v.to_canonical()
            for k, v in sorted(yuba_ev.root_outputs.items())
        }

        return (
            {"resources": tofu_resources, "outputs": tofu_outputs},
            {"resources": yuba_resources, "outputs": yuba_outputs, "payload": build_graph_payload(yuba_ev)},
        )


def _canonicalize_yuba_resources(ev: EvaluationResult) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for addr, inst in sorted(ev.instances.items()):
        if inst.mode != "managed":
            continue
        inp_tv = inst.attributes.get("input")
        inp_c = inp_tv.to_canonical() if inp_tv is not None else None
        out_c = inp_c if inst.resource_type == "terraform_data" else None
        out[addr] = {
            "type": inst.resource_type,
            "input": inp_c,
            "output": out_c,
        }
    return out


def compare_snapshots(
    case_name: str,
    tofu_snap: dict[str, Any],
    yuba_snap: dict[str, Any],
    *,
    forbidden_secrets: list[str] | None = None,
) -> OracleComparison:
    """Compare canonical OpenTofu snapshot against Yuba snapshot byte-for-byte."""
    diffs: list[str] = []

    t_res = tofu_snap["resources"]
    y_res = yuba_snap["resources"]
    if set(t_res.keys()) != set(y_res.keys()):
        missing = sorted(set(t_res.keys()) - set(y_res.keys()))
        extra = sorted(set(y_res.keys()) - set(t_res.keys()))
        if missing:
            diffs.append(f"Missing resources in Yuba ({len(missing)}): {missing[:5]}")
        if extra:
            diffs.append(f"Extra resources in Yuba ({len(extra)}): {extra[:5]}")

    for addr in sorted(set(t_res.keys()) & set(y_res.keys())):
        t_json = json.dumps(t_res[addr], sort_keys=True)
        y_json = json.dumps(y_res[addr], sort_keys=True)
        if t_json != y_json:
            diffs.append(f"Resource mismatch at {addr}:\n  tofu: {t_json[:300]}\n  yuba: {y_json[:300]}")
            if len(diffs) >= 10:
                break

    t_out = tofu_snap["outputs"]
    y_out = yuba_snap["outputs"]
    if set(t_out.keys()) != set(y_out.keys()):
        diffs.append(f"Output key mismatch: missing={sorted(set(t_out) - set(y_out))}, extra={sorted(set(y_out) - set(t_out))}")
    for oname in sorted(set(t_out.keys()) & set(y_out.keys())):
        tj = json.dumps(t_out[oname], sort_keys=True)
        yj = json.dumps(y_out[oname], sort_keys=True)
        if tj != yj:
            diffs.append(f"Output mismatch at output.{oname}:\n  tofu: {tj[:300]}\n  yuba: {yj[:300]}")

    # Strict sensitivity scrubbing check
    if forbidden_secrets and "payload" in yuba_snap:
        payload_text = json.dumps(yuba_snap["payload"])
        for secret in forbidden_secrets:
            if secret in payload_text:
                diffs.append(f"SECURITY FAILURE: sensitive secret {secret!r} leaked into Yuba output payload!")

    return OracleComparison(
        case_name=case_name,
        passed=(len(diffs) == 0),
        resource_count=len(t_res),
        output_count=len(t_out),
        diffs=diffs,
    )


def verify_case(config_dir: Path, *, forbidden_secrets: list[str] | None = None) -> OracleComparison:
    tofu_snap, yuba_snap = run_tofu_oracle(config_dir)
    return compare_snapshots(config_dir.name, tofu_snap, yuba_snap, forbidden_secrets=forbidden_secrets)
