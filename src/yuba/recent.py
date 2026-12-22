"""Recently opened infrastructures: `$YUBA_CACHE_DIR/recent.json`, readable URL slugs and var-file discovery."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from yuba.redact import clean_source_url
from yuba.remote import parse_module_source
from yuba.semantic import _atomic_write_json

MAX_RECENT = 50
_VAR_FILE_SUFFIXES = (".auto.tfvars.json", ".auto.tfvars", ".tfvars.json", ".tfvars")
_SKIPPED_DIRS = frozenset({"node_modules", "modules"})
_LOCK = threading.RLock()


def recent_path() -> Path:
    return Path(os.environ.get("YUBA_CACHE_DIR") or Path.home() / ".cache" / "yuba") / "recent.json"


# ---------------------------------------------------------------------------
# Sources and names
# ---------------------------------------------------------------------------


def is_url_source(source: str) -> bool:
    return not Path(source).expanduser().exists() and parse_module_source(source)["kind"] in ("git", "archive")


def clean_source(source: str) -> str:
    """What may be stored and shown: an absolute directory, or a URL without credentials."""
    source = source.strip()
    return clean_source_url(source) if is_url_source(source) else str(Path(source).expanduser().resolve())


def _source_key(source: str) -> tuple[str, ...]:
    """Equal for spellings of one location, e.g. a GitLab browser URL and `repo.git//dir?ref=main`."""
    if not is_url_source(source):
        return ("dir", str(Path(source).expanduser().resolve()))
    p = parse_module_source(source)
    return (p["kind"], p["url"].removesuffix(".git").rstrip("/"), p["subdir"], p["ref"])


def normalize_var_files(root: Path, var_files: list[str]) -> list[str]:
    """Paths relative to the infra root where possible, so an entry reads `tfvars/prod.tfvars`."""
    out: list[str] = []
    for vf in var_files:
        path = (root / Path(vf).expanduser()).resolve()
        with contextlib.suppress(ValueError):
            path = path.relative_to(root.resolve())
        out.append(str(path))
    return out


def _slug_segment(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")


def _repo_segments(source: str) -> list[str]:
    """`[repo, sub, dir]` of a URL or of a directory inside a git checkout; otherwise the directory name."""
    if is_url_source(source):
        parsed = parse_module_source(source)
        repo = re.split(r"[/:]", parsed["url"].rstrip("/"))[-1]
        repo = re.sub(r"\.(git|zip|tgz|tar\.\w+)$", "", repo)
        return [repo, *parsed["subdir"].split("/")]
    root = Path(source)
    home = Path.home()
    for i, parent in enumerate((root, *root.parents)):
        if i > 4 or parent == home or parent == Path(parent.anchor):
            break
        if (parent / ".git").exists():
            return [parent.name, *root.relative_to(parent).parts]
    return [root.name]


def _variant(var_files: list[str]) -> str:
    stems = []
    for vf in var_files:
        name = Path(vf).name
        suffix = next((s for s in _VAR_FILE_SUFFIXES if name.endswith(s)), "")
        stem = name.removesuffix(suffix)
        if stem != "terraform":
            stems.append(stem)
    return "-".join(stems)


def describe(source: str, var_files: list[str]) -> tuple[str, str]:
    """`(slug, name)`, e.g. `("vpc-example/staging", "vpc-example · staging")`."""
    segments = [s for s in map(_slug_segment, _repo_segments(source)) if s] or ["infra"]
    variant = _variant(var_files)
    slug = "/".join([*segments, *([v] if (v := _slug_segment(variant)) else [])])
    return slug, " · ".join(["/".join(segments), *([variant] if variant else [])])


def discover_var_files(root: Path, *, max_depth: int = 2, limit: int = 200) -> list[str]:
    """`*.tfvars(.json)` below `root`, relative; files OpenTofu loads by itself are left out."""
    found: list[str] = []

    def _scan(directory: Path, depth: int) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for p in entries:
            if len(found) >= limit:
                return
            if p.name.startswith("."):
                continue
            if p.is_dir():
                if depth < max_depth and not p.is_symlink() and p.name not in _SKIPPED_DIRS:
                    _scan(p, depth + 1)
            elif p.name.endswith((".tfvars", ".tfvars.json")):
                automatic = p.name.startswith("terraform.tfvars") or ".auto.tfvars" in p.name
                if not (depth == 0 and automatic):
                    found.append(str(p.relative_to(root)))

    _scan(root, 0)
    return found


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Serialize read-modify-write between the hub and concurrently running CLI commands (POSIX only)."""
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:
            yield
            return
        with open(path.with_name(f".{path.name}.lock"), "w", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield


class RecentRegistry:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or recent_path()

    def _read(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        entries = data.get("entries") if isinstance(data, dict) else None
        return [_normalize(e) for e in entries if _is_entry(e)] if isinstance(entries, list) else []

    def _write(self, entries: list[dict[str, Any]]) -> None:
        entries.sort(key=lambda e: e["lastOpenedAt"], reverse=True)
        _atomic_write_json(self.path, {"version": 1, "entries": entries[:MAX_RECENT]})

    def entries(self) -> list[dict[str, Any]]:
        return sorted(self._read(), key=lambda e: e["lastOpenedAt"], reverse=True)

    def get(self, slug: str) -> dict[str, Any] | None:
        return next((e for e in self._read() if e["slug"] == slug), None)

    def find(self, source: str, var_files: list[str], values_file: str = "") -> dict[str, Any] | None:
        key = _source_key(clean_source(source))
        for e in self._read():
            if e["varFiles"] == var_files and e["valuesFile"] == values_file and _source_key(e["source"]) == key:
                return e
        return None

    def record(
        self,
        source: str,
        *,
        var_files: list[str] | None = None,
        values_file: str = "",
        fetch: bool = False,
        counts: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Add or refresh an entry; an infra opened again keeps its slug, so bookmarks stay valid."""
        source = clean_source(source)
        var_files = list(var_files or [])
        with _file_lock(self.path):
            entries = self._read()
            known = self.find(source, var_files, values_file)
            base, name = describe(source, var_files)
            others = [e for e in entries if known is None or e["slug"] != known["slug"]]
            slug, n = (known["slug"], 0) if known else (base, 2)
            taken = {e["slug"] for e in others}
            while slug in taken:
                slug, n = f"{base}-{n}", n + 1
            entry = {
                "slug": slug,
                "name": name,
                "source": source,
                "varFiles": var_files,
                "valuesFile": values_file,
                "fetch": fetch,
                "lastOpenedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "counts": {k: int((counts or {}).get(k, 0)) for k in ("nodes", "modules", "edges")},
            }
            self._write([entry, *others])
            return entry

    def remove(self, slug: str) -> bool:
        with _file_lock(self.path):
            entries = self._read()
            kept = [e for e in entries if e["slug"] != slug]
            if len(kept) == len(entries):
                return False
            self._write(kept)
            return True


def _is_entry(e: Any) -> bool:
    return (
        isinstance(e, dict)
        and all(isinstance(e.get(k), str) and e[k] for k in ("slug", "source"))
        and isinstance(e.get("varFiles", []), list)
        and all(isinstance(v, str) for v in e.get("varFiles", []))
    )


def _normalize(e: dict[str, Any]) -> dict[str, Any]:
    raw_counts = e.get("counts")
    counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
    return {
        "slug": e["slug"],
        "name": str(e.get("name") or e["slug"]),
        "source": clean_source_url(e["source"]) if "://" in e["source"] else e["source"],
        "varFiles": list(e.get("varFiles", [])),
        "valuesFile": str(e.get("valuesFile") or ""),
        "fetch": bool(e.get("fetch")),
        "lastOpenedAt": str(e.get("lastOpenedAt") or ""),
        "counts": {k: c if isinstance(c := counts.get(k), int) else 0 for k in ("nodes", "modules", "edges")},
    }


def payload_counts(payload: dict[str, Any]) -> dict[str, int]:
    c = payload["meta"]["counts"]
    return {"nodes": c["nodes"], "modules": c["modules"], "edges": c["valueFlowEdges"]}


def _in_ci() -> bool:
    """CI systems set `CI`, mostly to `true`, some to their own name."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no", "off")


def record_opened(
    source: str,
    root: Path,
    payload: dict[str, Any],
    *,
    var_files: list[Path] | None = None,
    values_file: Path | None = None,
    fetch: bool = False,
) -> dict[str, Any] | None:
    """Remember a CLI run (not in CI); a read-only or full cache directory must not fail the command."""
    if _in_ci():
        return None
    try:
        return RecentRegistry().record(
            source,
            var_files=normalize_var_files(root, [str(v) for v in var_files or []]),
            values_file=str(values_file or ""),
            fetch=fetch,
            counts=payload_counts(payload),
        )
    except OSError as exc:
        print(f"yuba: could not update {recent_path()}: {exc}", file=sys.stderr)
        return None
