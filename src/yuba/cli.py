"""Yuba CLI: offline OpenTofu/Terraform static evaluator and interactive diagram visualizer."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import sys
import webbrowser
from pathlib import Path
from typing import Any

from yuba import __version__
from yuba.diff import diff_git_refs, diff_paths
from yuba.evaluator import Evaluator
from yuba.hub import run_hub
from yuba.recent import record_opened
from yuba.redact import redact_text
from yuba.remote import resolve_root_dir
from yuba.render import render_html, write_diagram_html
from yuba.schema import build_graph_payload
from yuba.semantic import analyze_semantics, load_user_links, resolve_moved_address, save_user_links
from yuba.server import run_server


def _version() -> str:
    try:
        return importlib.metadata.version("yuba")
    except importlib.metadata.PackageNotFoundError:
        return __version__


def _parse_vars(raw_list: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw_list or []:
        if "=" not in item:
            raise ValueError(f"--var must be key=value, got {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _add_common_eval_args(p: argparse.ArgumentParser, *, dir_default: str | None = ".") -> None:
    p.add_argument(
        "dir",
        nargs="?",
        default=dir_default,
        help="Root directory, or a git/archive URL (repo//subdir?ref=tag) to download "
        f"(default: {dir_default or 'none, start the hub'})",
    )
    p.add_argument("--var-file", action="append", default=[], help="Additional .tfvars / .tfvars.json file(s)")
    p.add_argument("--var", action="append", default=[], help="Override root variable (key=value)")
    p.add_argument("--values-file", default=None, help="Optional yuba.values.json supply file")
    p.add_argument("--fetch", action="store_true", help="Fetch remote git/registry/archive modules into ~/.cache/yuba")


def _add_deterministic_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--deterministic",
        action="store_true",
        help="Byte-for-byte identical output for unchanged input: no timestamps or absolute paths, for checking in",
    )


def _add_check_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; exit 1 if the output file is missing or out of date (implies --deterministic)",
    )


def _dump_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _write_outputs(payload: dict[str, Any], output: str, json_out: str | None) -> Path:
    out_path = write_diagram_html(payload, Path(output).resolve())
    if json_out:
        jp = Path(json_out).resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(_dump_json(payload), encoding="utf-8", newline="\n")
    return out_path


def _check_outputs(payload: dict[str, Any], output: str, json_out: str | None) -> int:
    expected = {output: render_html(payload)}
    if json_out:
        expected[json_out] = _dump_json(payload)
    stale = 0
    for name, text in expected.items():
        path = Path(name)
        if not path.is_file():
            problem = "is missing"
        elif path.read_bytes() != text.encode("utf-8"):
            problem = "is out of date"
        else:
            print(f"{name} is up to date")
            continue
        stale = 1
        print(f"yuba: {name} {problem}; run the same command with --deterministic instead of --check", file=sys.stderr)
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="yuba",
        description="Offline OpenTofu/Terraform static evaluator and interactive infrastructure diagrammer.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # diagram
    p_diag = sub.add_parser("diagram", help="Evaluate a Terraform/OpenTofu directory and write a self-contained HTML diagram.")
    _add_common_eval_args(p_diag)
    p_diag.add_argument("-o", "--output", default="yuba-diagram.html", help="Output HTML file path")
    p_diag.add_argument("--json", dest="json_out", default=None, help="Also write raw graph JSON payload to path")
    p_diag.add_argument("--validate", action="store_true", help="Validate JSON payload against Yuba schema")
    p_diag.add_argument("--open", action="store_true", help="Open generated diagram in default browser")
    p_diag.add_argument("--no-recent", action="store_true", help="Do not add this run to the hub's recent list (default with --check or CI=true)")
    _add_deterministic_arg(p_diag)
    _add_check_arg(p_diag)

    # serve
    p_serve = sub.add_parser("serve", help="Serve one diagram locally with live layout/link persistence, or without `dir` a hub for many.")
    _add_common_eval_args(p_serve, dir_default=None)
    p_serve.add_argument("--hub", action="store_true", help="Start the hub also when `dir` is given, and open `dir` in it")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")

    # diff
    p_diff = sub.add_parser("diff", help="Compare two Terraform/OpenTofu versions and render a color-coded diff diagram.")
    p_diff.add_argument("before", help="Before directory (or git repo dir with --git-refs)")
    p_diff.add_argument("after", nargs="?", default=None, help="After directory (optional if using --before-var-file/--after-var-file or --git-refs)")
    p_diff.add_argument("--before-var-file", action="append", default=[], help="tfvars file(s) for before version")
    p_diff.add_argument("--after-var-file", action="append", default=[], help="tfvars file(s) for after version")
    p_diff.add_argument("--git-refs", nargs=2, metavar=("REF_A", "REF_B"), default=None, help="Compare two git refs in repo")
    p_diff.add_argument("--subdir", default="", help="Subdirectory within git repo for --git-refs")
    p_diff.add_argument("--fetch", action="store_true", help="Fetch remote modules")
    p_diff.add_argument("-o", "--output", default="yuba-diff.html", help="Output HTML diff file")
    p_diff.add_argument("--json", dest="json_out", default=None, help="Also write diff JSON payload")
    _add_deterministic_arg(p_diff)
    _add_check_arg(p_diff)

    # links
    p_links = sub.add_parser("links", help="Inspect, validate, and apply `moved` updates to yuba.links.json.")
    _add_common_eval_args(p_links)
    p_links.add_argument("--fix-moved", action="store_true", help="Rewrite yuba.links.json applying `moved` block targets")
    p_links.add_argument("--prune-conflicts", action="store_true", help="Remove links whose endpoints no longer exist")

    # eval
    p_eval = sub.add_parser("eval", help="Evaluate directory and emit versioned JSON graph to stdout.")
    _add_common_eval_args(p_eval)
    p_eval.add_argument("--validate", action="store_true", help="Validate JSON payload against Yuba schema")
    _add_deterministic_arg(p_eval)

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (ValueError, FileNotFoundError, NotADirectoryError) as exc:
        print(f"yuba: error: {redact_text(str(exc))}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:

    if args.cmd == "diagram":
        root = resolve_root_dir(args.dir)
        var_files = [Path(f).resolve() for f in args.var_file]
        values_file = Path(args.values_file).resolve() if args.values_file else None
        ev = Evaluator(
            root,
            var_files=var_files,
            cli_vars=_parse_vars(args.var),
            values_file=values_file,
            fetch=args.fetch,
            deterministic=args.deterministic or args.check,
        ).evaluate()
        payload = build_graph_payload(ev, validate=args.validate)
        if args.check:
            return _check_outputs(payload, args.output, args.json_out)
        if not args.no_recent:
            record_opened(args.dir, root, payload, var_files=var_files, values_file=values_file, fetch=args.fetch)
        out_path = _write_outputs(payload, args.output, args.json_out)
        c = payload["meta"]["counts"]
        print(
            f"Wrote {out_path} ({c['nodes']} nodes, {c['modules']} modules, "
            f"{c['valueFlowEdges']} value-flow edges, {c['semanticEdges']} semantic edges, "
            f"{c['diagnostics']} diagnostics)"
        )
        if args.open:
            webbrowser.open(out_path.as_uri())
        return 0

    if args.cmd == "serve":
        var_files = [Path(f).resolve() for f in args.var_file]
        cli_vars = _parse_vars(args.var)
        values_file = Path(args.values_file).resolve() if args.values_file else None
        if args.dir is None or args.hub:
            if args.dir is None and (var_files or cli_vars or values_file or args.fetch):
                raise ValueError("--var-file, --var, --values-file and --fetch need a directory or URL")
            run_hub(
                host=args.host,
                port=args.port,
                source=args.dir,
                var_files=var_files,
                cli_vars=cli_vars,
                values_file=values_file,
                fetch=args.fetch,
            )
            return 0
        run_server(
            resolve_root_dir(args.dir),
            host=args.host,
            port=args.port,
            var_files=var_files,
            cli_vars=cli_vars,
            values_file=values_file,
            fetch=args.fetch,
            source=args.dir,
        )
        return 0

    if args.cmd == "diff":
        before_path = Path(args.before).resolve()
        deterministic = args.deterministic or args.check
        if args.git_refs:
            payload = diff_git_refs(
                before_path, *args.git_refs, subdir=args.subdir, fetch=args.fetch, deterministic=deterministic
            )
        else:
            after_path = Path(args.after).resolve() if args.after else before_path
            payload = diff_paths(
                before_path,
                after_path,
                before_var_files=[Path(f).resolve() for f in args.before_var_file] or None,
                after_var_files=[Path(f).resolve() for f in args.after_var_file] or None,
                fetch=args.fetch,
                deterministic=deterministic,
            )
        if args.check:
            return _check_outputs(payload, args.output, args.json_out)
        out_path = _write_outputs(payload, args.output, args.json_out)
        dc = payload["diffSummary"]["counts"]
        print(
            f"Wrote diff {out_path} (+{dc['added']} added, -{dc['removed']} removed, "
            f"~{dc['changed']} changed, ->{dc['moved']} moved, ={dc['unchanged']} unchanged)"
        )
        return 0

    if args.cmd == "links":
        root = resolve_root_dir(args.dir)
        ev = Evaluator(
            root,
            var_files=[Path(f).resolve() for f in args.var_file],
            cli_vars=_parse_vars(args.var),
            values_file=Path(args.values_file).resolve() if args.values_file else None,
            fetch=args.fetch,
        ).evaluate()
        sem = analyze_semantics(ev)
        links = load_user_links(root)
        print(f"Custom links in {root / 'yuba.links.json'}: {len(links)}")
        for upd in sem.moved_link_updates:
            print(f"  MOVED  {upd['id']}: {upd['from']}  ==>  {upd['to']}")
        for conf in sem.link_conflicts:
            print(f"  CONFLICT  {conf['link'].get('id', '?')}: {conf['reason']}")
        if args.fix_moved or args.prune_conflicts:
            valid = set(ev.instances.keys()) | {"__internet__"}
            updated: list[dict[str, object]] = []
            for ln in links:
                item = dict(ln)
                if args.fix_moved:
                    item["source"] = resolve_moved_address(str(item.get("source", "")), ev.moved)
                    item["target"] = resolve_moved_address(str(item.get("target", "")), ev.moved)
                if args.prune_conflicts and (item.get("source") not in valid or item.get("target") not in valid):
                    continue
                updated.append(item)
            save_user_links(root, updated)
            print(f"Saved {len(updated)} link(s) to {root / 'yuba.links.json'}")
        return 1 if (sem.link_conflicts and not args.prune_conflicts) else 0

    if args.cmd == "eval":
        root = resolve_root_dir(args.dir)
        ev = Evaluator(
            root,
            var_files=[Path(f).resolve() for f in args.var_file],
            cli_vars=_parse_vars(args.var),
            values_file=Path(args.values_file).resolve() if args.values_file else None,
            fetch=args.fetch,
            deterministic=args.deterministic,
        ).evaluate()
        payload = build_graph_payload(ev, validate=args.validate)
        sys.stdout.write(_dump_json(payload))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
