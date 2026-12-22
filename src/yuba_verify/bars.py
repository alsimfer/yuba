"""Verification CLI powering make bar-tofu, prove, remote, corpus, demo, and scenario 1..10."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from yuba.diff import diff_paths
from yuba.evaluator import Evaluator
from yuba.render import write_diagram_html
from yuba.schema import build_graph_payload
from yuba.semantic import analyze_semantics, save_user_links
from yuba_verify.generate import generate_aws_demo, generate_tofu_suite
from yuba_verify.oracle import compare_snapshots, run_tofu_oracle, verify_case


def cmd_bar_tofu(seed: int = 42, large_resources: int = 3000) -> int:
    print("=== Hard Bar 1: Exact Byte-for-Byte OpenTofu Parity ===")
    t0 = time.perf_counter()
    total_resources = 0
    total_outputs = 0
    failures = 0

    with tempfile.TemporaryDirectory(prefix="yuba-bar-tofu-") as tmp:
        cases = generate_tofu_suite(Path(tmp), seed=seed, large_resources=large_resources)
        for case_dir in cases:
            forbidden = ["super-secret-value-xyz"] if "sensitivity" in case_dir.name else None
            c0 = time.perf_counter()
            res = verify_case(case_dir, forbidden_secrets=forbidden)
            dt = (time.perf_counter() - c0) * 1000
            total_resources += res.resource_count
            total_outputs += res.output_count
            status = "PASS" if res.passed else "FAIL"
            print(
                f"  [{status}] {res.case_name:<34} "
                f"{res.resource_count:>5} resources, {res.output_count:>3} outputs ({dt:>6.0f} ms)"
            )
            if not res.passed:
                failures += 1
                for diff in res.diffs:
                    print(f"         -> {diff}")

            # Extra value-flow precision assertion on Case 17
            if case_dir.name == "17_branch_and_index_precision":
                ev = Evaluator(case_dir).evaluate()
                vf = {(e["source"], e["target"]) for e in ev.value_flow_edges}
                if ("terraform_data.primary", "terraform_data.chosen_branch") not in vf or (
                    "terraform_data.backup",
                    "terraform_data.chosen_branch",
                ) in vf:
                    failures += 1
                    print("         -> FAIL: conditional branch value-flow leaked untaken branch!")
                if ("terraform_data.primary", "terraform_data.chosen_lookup") not in vf or (
                    "terraform_data.backup",
                    "terraform_data.chosen_lookup",
                ) in vf:
                    failures += 1
                    print("         -> FAIL: lookup() value-flow leaked unselected map entry!")

    elapsed = time.perf_counter() - t0
    print(
        f"\nSummary: {len(cases) - failures}/{len(cases)} cases passed, "
        f"{total_resources} total resources, {total_outputs} verified outputs in {elapsed:.1f}s."
    )
    if failures:
        return 1
    print("PASS: Hard Bar 1 (100% exact OpenTofu parity verified).")
    return 0


def cmd_prove() -> int:
    """Fault-injection self-test proving the oracle catches bugs."""
    print("=== Oracle Fault-Injection Self-Test (`make prove`) ===")
    with tempfile.TemporaryDirectory(prefix="yuba-prove-") as tmp:
        cases = generate_tofu_suite(Path(tmp), large_resources=10)
        sens_case = next(c for c in cases if "sensitivity" in c.name)
        tofu_snap, yuba_snap = run_tofu_oracle(sens_case)

        # Baseline must pass
        base = compare_snapshots("baseline", tofu_snap, yuba_snap, forbidden_secrets=["super-secret-value-xyz"])
        if not base.passed:
            print("FAIL: baseline failed before fault injection:", base.diffs)
            return 1

        faults: list[tuple[str, Any]] = [
            ("dropped_resource", lambda s: s["resources"].pop("terraform_data.public_check")),
            ("mutated_value", lambda s: s["resources"]["terraform_data.public_check"].__setitem__("input", {"tampered": True})),
            ("extra_resource", lambda s: s["resources"].__setitem__("terraform_data.ghost", {"type": "terraform_data", "input": 1, "output": 1})),
            ("leaked_secret", lambda s: s["payload"]["meta"].__setitem__("leak", "super-secret-value-xyz")),
        ]
        for fname, mutate in faults:
            corrupted = copy.deepcopy(yuba_snap)
            mutate(corrupted)
            comp = compare_snapshots(fname, tofu_snap, corrupted, forbidden_secrets=["super-secret-value-xyz"])
            if comp.passed:
                print(f"  [FAIL] Fault {fname} was NOT caught by oracle!")
                return 1
            print(f"  [CAUGHT] {fname:<18} -> {comp.diffs[0].splitlines()[0]}")

    print("PASS: All 4 injected faults caught by oracle.")
    return 0


def cmd_remote() -> int:
    """Verify remote git module placeholder (offline) AND --fetch cloning with //subdir?ref=tag."""
    print("=== Remote Module Resolution Test (`make remote`) ===")
    with tempfile.TemporaryDirectory(prefix="yuba-remote-") as tmp:
        root = Path(tmp)
        repo = root / "remote_repo"
        mod_dir = repo / "modules" / "vpc"
        mod_dir.mkdir(parents=True)
        (mod_dir / "main.tf").write_text(
            'variable "cidr" { type = string }\n'
            'resource "aws_vpc" "this" { cidr_block = var.cidr }\n'
            'output "vpc_id" { value = aws_vpc.this.id }\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@yuba.local"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Yuba Test"], cwd=repo, check=True)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "commit.gpgSign=false", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "tag.gpgSign=false", "tag", "-a", "v1.0.0", "-m", "v1.0.0"], cwd=repo, check=True)

        caller = root / "caller"
        caller.mkdir()
        (caller / "main.tf").write_text(
            f'module "net" {{\n'
            f'  source = "file://{repo.resolve()}//modules/vpc?ref=v1.0.0"\n'
            f'  cidr   = "10.99.0.0/16"\n'
            f'}}\n',
            encoding="utf-8",
        )

        # 1. Offline without --fetch -> placeholder box
        ev_off = Evaluator(caller, fetch=False).evaluate()
        mod_off = ev_off.modules.get("module.net")
        if mod_off is None or not mod_off.is_placeholder:
            print("FAIL: expected module.net to be a placeholder without --fetch")
            return 1
        print(f"  [PASS] Offline mode: module.net rendered as placeholder (ref={mod_off.ref})")

        # 2. With --fetch -> clones into isolated cache and evaluates inner aws_vpc
        cache_dir = root / "cache"
        ev_on = Evaluator(caller, fetch=True, cache_dir=cache_dir).evaluate()
        mod_on = ev_on.modules.get("module.net")
        if mod_on is None or mod_on.is_placeholder or "module.net.aws_vpc.this" not in ev_on.instances:
            print("FAIL: expected --fetch to clone and evaluate module.net.aws_vpc.this")
            return 1
        print(f"  [PASS] --fetch mode: cloned commit {mod_on.commit}, evaluated {len(ev_on.instances)} resource(s)")

    print("PASS: Remote module placeholder & git fetch verified.")
    return 0


def cmd_corpus(corpus_dir: Path, out_dir: Path) -> int:
    """Evaluate a Terraform repository, plus `variants/minimal.tfvars` and a diff if present, and write HTML diagrams."""
    print(f"=== Corpus Verification: {corpus_dir} ===")
    if not corpus_dir.is_dir():
        print(f"Corpus directory not found at {corpus_dir}")
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)

    ev_def = Evaluator(corpus_dir).evaluate()
    p_def = build_graph_payload(ev_def, validate=True)
    html_def = write_diagram_html(p_def, out_dir / "corpus-default.html")
    c = p_def["meta"]["counts"]
    print(
        f"  [PASS] default: {c['nodes']} nodes ({c['resources']} res, {c['dataSources']} data), "
        f"{c['modules']} modules, {c['valueFlowEdges']} vf edges, {c['semanticEdges']} semantic edges, "
        f"{c['diagnostics']} diagnostics -> {html_def}"
    )

    min_tfvars = corpus_dir / "variants" / "minimal.tfvars"
    if min_tfvars.is_file():
        ev_min = Evaluator(corpus_dir, var_files=[min_tfvars]).evaluate()
        p_min = build_graph_payload(ev_min, validate=True)
        html_min = write_diagram_html(p_min, out_dir / "corpus-minimal.html")
        cm = p_min["meta"]["counts"]
        print(
            f"  [PASS] minimal: {cm['nodes']} nodes, {cm['modules']} modules, "
            f"{cm['diagnostics']} diagnostics -> {html_min}"
        )

        diff_payload = diff_paths(corpus_dir, corpus_dir, before_var_files=[min_tfvars], after_var_files=None)
        html_diff = write_diagram_html(diff_payload, out_dir / "corpus-diff.html")
        dc = diff_payload["diffSummary"]["counts"]
        print(
            f"  [PASS] diff (minimal -> default): +{dc['added']} added, -{dc['removed']} removed, "
            f"~{dc['changed']} changed -> {html_diff}"
        )

    if c["diagnostics"] > 0:
        print("FAIL: expected 0 diagnostics")
        return 1
    return 0


def cmd_demo(out_dir: Path, resources: int, regions: int, services: int, seed: int) -> int:
    demo_tf = out_dir / f"demo-{resources}"
    if demo_tf.exists():
        shutil.rmtree(demo_tf)
    generate_aws_demo(demo_tf, resources=resources, regions=regions, services=services, seed=seed)
    ev = Evaluator(demo_tf).evaluate()
    payload = build_graph_payload(ev, validate=True)
    html_path = write_diagram_html(payload, out_dir / f"demo-{resources}.html")
    c = payload["meta"]["counts"]
    print(
        f"Generated AWS demo ({demo_tf}): {c['resources']} resources (requested {resources}), "
        f"{c['nodes']} total nodes, {c['modules']} modules, {c['valueFlowEdges']} value-flow edges, "
        f"{c['semanticEdges']} semantic edges -> {html_path}"
    )
    return 0


def cmd_scenario(n: int, out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    if n == 1:
        return cmd_demo(out_dir / "scenario-1", resources=45, regions=1, services=2, seed=1)
    if n == 2:
        return cmd_demo(out_dir / "scenario-2", resources=90, regions=2, services=3, seed=2)
    if n == 3:
        # Diff between two versions with added/removed/changed/moved
        sdir = out_dir / "scenario-3"
        v1 = sdir / "v1"
        v2 = sdir / "v2"
        shutil.rmtree(sdir, ignore_errors=True)
        v1.mkdir(parents=True)
        v2.mkdir(parents=True)
        (v1 / "main.tf").write_text(
            'resource "aws_vpc" "main" { cidr_block = "10.0.0.0/16" }\n'
            'resource "aws_subnet" "old_sub" { vpc_id = aws_vpc.main.id cidr_block = "10.0.1.0/24" }\n'
            'resource "aws_s3_bucket" "legacy" { bucket = "old-bucket" }\n',
            encoding="utf-8",
        )
        (v2 / "main.tf").write_text(
            'resource "aws_vpc" "main" { cidr_block = "10.0.0.0/16" enable_dns_hostnames = true }\n'
            'resource "aws_subnet" "app_sub" { vpc_id = aws_vpc.main.id cidr_block = "10.0.1.0/24" }\n'
            'resource "aws_s3_bucket" "audit" { bucket = "new-audit-bucket" }\n'
            'moved { from = aws_subnet.old_sub to = aws_subnet.app_sub }\n',
            encoding="utf-8",
        )
        dp = diff_paths(v1, v2)
        out = write_diagram_html(dp, sdir / "diff.html")
        print(f"Scenario 3 (Diff): {dp['diffSummary']['counts']} -> {out}")
        return 0
    if n == 4:
        # Custom link following a `moved` block
        sdir = out_dir / "scenario-4"
        shutil.rmtree(sdir, ignore_errors=True)
        sdir.mkdir(parents=True)
        (sdir / "main.tf").write_text(
            'resource "aws_sqs_queue" "orders" { name = "orders" }\n'
            'resource "aws_lambda_function" "worker_v2" { function_name = "worker" }\n'
            'moved { from = aws_lambda_function.worker to = aws_lambda_function.worker_v2 }\n',
            encoding="utf-8",
        )
        save_user_links(sdir, [{"id": "user:1", "source": "aws_sqs_queue.orders", "target": "aws_lambda_function.worker", "kind": "custom", "label": "async events"}])
        ev = Evaluator(sdir).evaluate()
        sem = analyze_semantics(ev)
        out = write_diagram_html(build_graph_payload(ev, sem), sdir / "moved-links.html")
        print(f"Scenario 4 (Moved custom link): updates={sem.moved_link_updates}, conflicts={len(sem.link_conflicts)} -> {out}")
        return 0 if (len(sem.moved_link_updates) == 1 and len(sem.link_conflicts) == 0) else 1
    if n == 5:
        # Link conflict detection
        sdir = out_dir / "scenario-5"
        shutil.rmtree(sdir, ignore_errors=True)
        sdir.mkdir(parents=True)
        (sdir / "main.tf").write_text('resource "aws_sqs_queue" "orders" { name = "orders" }\n', encoding="utf-8")
        save_user_links(sdir, [{"id": "user:broken", "source": "aws_sqs_queue.orders", "target": "aws_lambda_function.deleted", "kind": "custom", "label": "stale"}])
        ev = Evaluator(sdir).evaluate()
        sem = analyze_semantics(ev)
        out = write_diagram_html(build_graph_payload(ev, sem), sdir / "link-conflict.html")
        print(f"Scenario 5 (Link conflict): conflicts={len(sem.link_conflicts)} -> {out}")
        return 0 if len(sem.link_conflicts) == 1 else 1
    if n == 6:
        # Sensitivity scrubbing
        sdir = out_dir / "scenario-6"
        shutil.rmtree(sdir, ignore_errors=True)
        sdir.mkdir(parents=True)
        (sdir / "main.tf").write_text(
            'variable "api_key" { type = string sensitive = true default = "TOP-SECRET-999" }\n'
            'resource "aws_ssm_parameter" "k" { name = "/app/key" value = var.api_key }\n',
            encoding="utf-8",
        )
        payload = build_graph_payload(Evaluator(sdir).evaluate(), validate=True)
        leaked = "TOP-SECRET-999" in json.dumps(payload)
        out = write_diagram_html(payload, sdir / "sensitivity.html")
        print(f"Scenario 6 (Sensitivity scrubbing): leaked={leaked} -> {out}")
        return 1 if leaked else 0
    if n == 7:
        return cmd_remote()
    if n == 8:
        # Supply file yuba.values.json
        sdir = out_dir / "scenario-8"
        shutil.rmtree(sdir, ignore_errors=True)
        sdir.mkdir(parents=True)
        (sdir / "main.tf").write_text(
            'variable "env" { type = string }\n'
            'resource "aws_vpc" "main" { cidr_block = "10.0.0.0/16" tags = { Env = var.env } }\n'
            'output "vpc_id" { value = aws_vpc.main.id }\n',
            encoding="utf-8",
        )
        (sdir / "yuba.values.json").write_text(
            json.dumps({"variables": {"env": "staging"}, "attributes": {"aws_vpc.main.id": "vpc-supplied-123"}}),
            encoding="utf-8",
        )
        ev = Evaluator(sdir).evaluate()
        out_val = ev.root_outputs["vpc_id"].to_raw()
        out = write_diagram_html(build_graph_payload(ev), sdir / "values-supply.html")
        print(f"Scenario 8 (yuba.values.json): vpc_id={out_val} -> {out}")
        return 0 if out_val == "vpc-supplied-123" else 1
    if n == 9:
        # Branch & index value-flow precision
        with tempfile.TemporaryDirectory() as tmp:
            cases = generate_tofu_suite(Path(tmp), large_resources=10)
            c17 = next(c for c in cases if c.name == "17_branch_and_index_precision")
            ev = Evaluator(c17).evaluate()
            out = write_diagram_html(build_graph_payload(ev), out_dir / "scenario-9-precision.html")
            print(f"Scenario 9 (Value-flow precision): {len(ev.value_flow_edges)} exact edges -> {out}")
        return 0
    if n == 10:
        # Cross-module cycle
        with tempfile.TemporaryDirectory() as tmp:
            cases = generate_tofu_suite(Path(tmp), large_resources=10)
            c11 = next(c for c in cases if c.name == "11_cross_module_cycle")
            ev = Evaluator(c11).evaluate()
            out = write_diagram_html(build_graph_payload(ev), out_dir / "scenario-10-cycle.html")
            print(f"Scenario 10 (Cross-module cycle): final={ev.root_outputs['final'].to_raw()} -> {out}")
        return 0

    print(f"Unknown scenario {n}. Choose 1..10.")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="yuba-verify")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bt = sub.add_parser("bar-tofu")
    p_bt.add_argument("--seed", type=int, default=42)
    p_bt.add_argument("--large-resources", type=int, default=3000)

    sub.add_parser("prove")
    sub.add_parser("remote")

    p_corp = sub.add_parser("corpus")
    p_corp.add_argument("--corpus-dir", required=True)
    p_corp.add_argument("--out-dir", default="build/corpus")

    p_demo = sub.add_parser("demo")
    p_demo.add_argument("--out-dir", default="build/demo")
    p_demo.add_argument("--resources", type=int, default=120)
    p_demo.add_argument("--regions", type=int, default=2)
    p_demo.add_argument("--services", type=int, default=4)
    p_demo.add_argument("--seed", type=int, default=42)

    p_sc = sub.add_parser("scenario")
    p_sc.add_argument("n", type=int)
    p_sc.add_argument("--out-dir", default="build/scenarios")

    args = parser.parse_args(argv)
    if args.cmd == "bar-tofu":
        return cmd_bar_tofu(seed=args.seed, large_resources=args.large_resources)
    if args.cmd == "prove":
        return cmd_prove()
    if args.cmd == "remote":
        return cmd_remote()
    if args.cmd == "corpus":
        return cmd_corpus(Path(args.corpus_dir).resolve(), Path(args.out_dir).resolve())
    if args.cmd == "demo":
        return cmd_demo(Path(args.out_dir).resolve(), args.resources, args.regions, args.services, args.seed)
    if args.cmd == "scenario":
        return cmd_scenario(args.n, Path(args.out_dir).resolve())
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
