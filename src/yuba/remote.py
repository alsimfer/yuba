"""Module source resolver: local paths, .terraform/modules reuse, git/registry/archive fetch."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
import urllib.request
import urllib.response
import zipfile
from dataclasses import dataclass
from pathlib import Path

from yuba.redact import clean_source_url, redact_text

CACHE_DIR = Path(os.environ.get("YUBA_CACHE_DIR", Path.home() / ".cache" / "yuba"))
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_GIT_URL_SCHEMES = ("https://", "http://", "ssh://", "git://", "file://")
_SCP_LIKE = re.compile(r"^[A-Za-z0-9._~-]+@[A-Za-z0-9.-]+:[^\s]+$")
_CONTROL = re.compile(r"[\x00-\x20\x7f]")


def _validate_git_url(url: str) -> None:
    """Allow only plain transports: no `ext::`/`fd::` helpers, no option-looking or whitespace values."""
    if not url or url.startswith("-") or _CONTROL.search(url):
        raise ValueError(f"refusing unsafe git URL: {redact_text(url)!r}")
    if url.startswith(_GIT_URL_SCHEMES) or _SCP_LIKE.match(url):
        return
    raise ValueError(f"unsupported git URL (use https://, ssh://, git://, file:// or user@host:path): {redact_text(url)!r}")


def _validate_ref(ref: str) -> None:
    if ref.startswith("-") or _CONTROL.search(ref) or ".." in ref:
        raise ValueError(f"refusing unsafe git ref: {ref!r}")


def _git(args: list[str], *, timeout: int, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run git non-interactively with dangerous transports disabled."""
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": "", "GCM_INTERACTIVE": "never"})
    cmd = ["git", "-c", "protocol.ext.allow=never", "-c", "protocol.fd.allow=never", *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=timeout, cwd=cwd, env=env)


_GITHUB_TREE = re.compile(r"^(https?://github\.com/[^/]+/[^/]+)/tree/([^/?#]+)(?:/([^?#]*))?(?:[?#].*)?$")
_GITLAB_TREE = re.compile(r"^(https?://[^/?#]+(?:/[^/?#]+)+?)/-/tree/([^/?#]+)(?:/([^?#]*))?(?:[?#].*)?$")
# A plain web URL with at least <group>/<repo>, on any host.
_HTTP_REPO = re.compile(r"^https?://[^/]+(?:/[^/]+){2,}/?$")


@dataclass
class ResolvedModule:
    """Result of resolving a module `source` string."""

    local_path: Path | None
    source: str
    kind: str  # "local" | "terraform_cache" | "git" | "registry" | "archive" | "remote_placeholder"
    ref: str = ""
    subdir: str = ""
    version: str = ""
    commit: str = ""
    error: str = ""

    @property
    def is_placeholder(self) -> bool:
        return self.local_path is None


def parse_module_source(source: str) -> dict[str, str]:
    """Parse OpenTofu/Terraform module source syntax including //subdir, ?ref=..., browser URLs."""
    s = source.strip()
    if s.startswith(("./", "../", "/")):
        return {"kind": "local", "url": s, "subdir": "", "ref": ""}

    # Browser URL: https://github.com/org/repo/tree/branch/sub/dir, or on any GitLab host
    # https://gitlab.example.com/group/subgroup/repo/-/tree/branch/sub/dir?ref_type=heads
    browser_m = _GITHUB_TREE.match(s) or _GITLAB_TREE.match(s)
    if browser_m:
        repo_url = browser_m.group(1).removesuffix(".git") + ".git"
        ref = urllib.parse.unquote(browser_m.group(2))
        subdir = urllib.parse.unquote(browser_m.group(3) or "").strip("/")
        return {"kind": "git", "url": repo_url, "subdir": subdir, "ref": ref}

    # Split query string first
    ref = ""
    base = s
    if "?" in base:
        base, qs = base.split("?", 1)
        params = urllib.parse.parse_qs(qs)
        if "ref" in params and params["ref"]:
            ref = params["ref"][0]

    # Explicit git:: prefix
    forced_git = False
    if base.startswith("git::"):
        forced_git = True
        base = base[5:]

    # Split //subdir (ignoring scheme's ://)
    subdir = ""
    scheme_end = base.find("://")
    search_from = scheme_end + 3 if scheme_end != -1 else 0
    dbl = base.find("//", search_from)
    if dbl != -1:
        subdir = base[dbl + 2 :].strip("/")
        base = base[:dbl]

    # Archive URLs
    if not forced_git and re.search(r"\.(zip|tar\.gz|tgz|tar\.bz2|tar\.xz)$", base, re.IGNORECASE):
        if base.startswith(("http://", "https://", "file://")):
            return {"kind": "archive", "url": base, "subdir": subdir, "ref": ref}

    # Git URLs: git@..., ssh://..., file://..., github.com/..., https://...git
    if (
        forced_git
        or base.startswith(("git@", "ssh://", "file://"))
        or base.endswith(".git")
        or base.startswith(("github.com/", "gitlab.com/", "bitbucket.org/"))
        or _HTTP_REPO.match(base)
    ):
        url = base if base.startswith("file://") else base.rstrip("/")
        if url.startswith(("github.com/", "gitlab.com/", "bitbucket.org/")):
            url = "https://" + url
        return {"kind": "git", "url": url, "subdir": subdir, "ref": ref}

    # Registry module: [hostname/]namespace/name/provider
    parts = base.split("/")
    if len(parts) in (3, 4) and all(parts):
        if len(parts) == 3:
            host = "registry.opentofu.org"
            ns, name, provider = parts
        else:
            host, ns, name, provider = parts
        return {
            "kind": "registry",
            "host": host,
            "namespace": ns,
            "name": name,
            "provider": provider,
            "url": base,
            "subdir": subdir,
            "ref": ref,
        }

    return {"kind": "unknown", "url": base, "subdir": subdir, "ref": ref}


def _safe_subdir(root: Path, subdir: str) -> Path:
    if not subdir:
        return root
    resolved_root = root.resolve()
    target = (resolved_root / subdir).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"module subdir escapes repository root: {subdir}") from exc
    return target


def _safe_extract_tar(tar_path: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise ValueError(f"unsafe archive member path: {member.name}")
            if member.issym() or member.islnk():
                link_target = (dest_resolved / Path(member.name).parent / member.linkname).resolve()
                try:
                    link_target.relative_to(dest_resolved)
                except ValueError as exc:
                    raise ValueError(f"unsafe symlink in archive: {member.name}") from exc
            target = (dest_resolved / member.name).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"archive member escapes destination: {member.name}") from exc
        tf.extractall(dest_resolved, filter="data")


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.filename.startswith("/") or ".." in Path(info.filename).parts:
                raise ValueError(f"unsafe zip member path: {info.filename}")
            target = (dest_resolved / info.filename).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"zip member escapes destination: {info.filename}") from exc
        zf.extractall(dest_resolved)


def _lookup_terraform_modules(root_dir: Path, module_key: str) -> Path | None:
    """Reuse what `tofu init` downloaded; the manifest may only point inside .terraform/modules."""
    modules_dir = (root_dir / ".terraform" / "modules").resolve()
    manifest = modules_dir / "modules.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for entry in data.get("Modules", []):
            if entry.get("Key") == module_key and isinstance(entry.get("Dir"), str) and entry["Dir"]:
                p: Path = (root_dir / entry["Dir"]).resolve()
                if p.is_dir() and p.is_relative_to(modules_dir):
                    return p
    except (OSError, ValueError, AttributeError):
        return None
    return None


def _git_head_sha(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return proc.stdout.strip()
    except Exception:
        return ""


def _fetch_git(url: str, ref: str, subdir: str, cache_dir: Path) -> ResolvedModule:
    _validate_git_url(url)
    if ref:
        _validate_ref(ref)
    # Keyed without credentials: a source reopened from the recent list, where they are stripped, finds its clone.
    public_url = clean_source_url(url)
    key = hashlib.sha256(f"git:{public_url}@{ref}".encode()).hexdigest()[:16]
    dest = cache_dir / "git" / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not (dest / ".git").exists():
        # Clone into a scratch dir and rename, so an interrupted clone is never reused as a cache hit.
        tmp = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=dest.parent))
        try:
            work = tmp / "repo"
            cloned = False
            if ref:
                try:
                    _git(["clone", "--depth", "1", "--branch", ref, "--", url, str(work)], timeout=120)
                    cloned = True
                except subprocess.CalledProcessError:
                    shutil.rmtree(work, ignore_errors=True)
            if not cloned:
                _git(["clone", "--", url, str(work)] if ref else ["clone", "--depth", "1", "--", url, str(work)], timeout=300)
                if ref:
                    _git(["-C", str(work), "checkout", "--detach", ref, "--"], timeout=60)
            if public_url != url:
                _git(["-C", str(work), "remote", "set-url", "origin", public_url], timeout=10)
            if dest.exists():
                shutil.rmtree(dest)
            os.replace(work, dest)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit code {exc.returncode}"
            raise ValueError(redact_text(f"git failed for {url}{'?ref=' + ref if ref else ''}: {reason}")) from exc
        except subprocess.TimeoutExpired:
            raise ValueError(f"git timed out for {public_url}") from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    commit = _git_head_sha(dest)
    target = _safe_subdir(dest, subdir)
    if not target.is_dir():
        return ResolvedModule(
            local_path=None,
            source=url,
            kind="remote_placeholder",
            ref=ref,
            subdir=subdir,
            commit=commit,
            error=f"subdir {subdir!r} not found in {url}",
        )
    return ResolvedModule(
        local_path=target,
        source=url,
        kind="git",
        ref=ref,
        subdir=subdir,
        commit=commit,
    )


def _download(url: str, target: Path) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        shutil.copy2(Path(urllib.parse.unquote(parsed.path)), target)
        return
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported archive URL scheme: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "yuba/0.1"})
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, target.open("wb") as out:
        while chunk := resp.read(1 << 20):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError(f"archive larger than {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB: {url}")
            out.write(chunk)


def _fetch_archive(url: str, subdir: str, cache_dir: Path) -> ResolvedModule:
    key = hashlib.sha256(f"archive:{url}".encode()).hexdigest()[:16]
    dest = cache_dir / "archive" / key
    if not dest.is_dir():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=dest.parent))
        try:
            fname = Path(urllib.parse.urlparse(url).path).name or "archive.tar.gz"
            archive_file = tmp / fname
            _download(url, archive_file)
            extracted = tmp / "content"
            extracted.mkdir()
            if fname.lower().endswith(".zip"):
                _safe_extract_zip(archive_file, extracted)
            else:
                _safe_extract_tar(archive_file, extracted)
            os.replace(extracted, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    # Unwrap single top-level directory if present (GitHub tarball style)
    entries = [p for p in dest.iterdir() if not p.name.startswith(".")]
    base = entries[0] if len(entries) == 1 and entries[0].is_dir() else dest
    target = _safe_subdir(base, subdir)
    if not target.is_dir():
        return ResolvedModule(
            local_path=None,
            source=url,
            kind="remote_placeholder",
            subdir=subdir,
            error=f"subdir {subdir!r} not found in {url}",
        )
    return ResolvedModule(local_path=target, source=url, kind="archive", subdir=subdir)


_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_EXACT_RE = re.compile(r"^=?\s*v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


def _parse_version(text: str) -> tuple[int, int, int, str] | None:
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0), m.group(4) or ""


def _version_key(v: tuple[int, int, int, str]) -> tuple[int, int, int, int, str]:
    # A release sorts above its prereleases.
    return v[0], v[1], v[2], 0 if v[3] else 1, v[3]


def _matches(v: tuple[int, int, int, str], op: str, raw: str) -> bool:
    c = _parse_version(raw)
    if c is None:
        raise ValueError(f"invalid version in constraint: {raw!r}")
    if v[3] and (op not in ("", "=") or v != c):
        return False  # prereleases only match an exact constraint
    kv, kc = _version_key(v), _version_key(c)
    if op in ("", "="):
        return v == c
    if op == "!=":
        return v != c
    if op == ">":
        return kv > kc
    if op == ">=":
        return kv >= kc
    if op == "<":
        return kv < kc
    if op == "<=":
        return kv <= kc
    if op == "~>":
        parts = raw.strip().lstrip("v").split("-")[0].split(".")
        if kv < kc:
            return False
        if len(parts) <= 2:
            return v[0] == c[0]
        return v[0] == c[0] and v[1] == c[1]
    raise ValueError(f"unsupported version operator: {op!r}")


def select_version(available: list[str], constraint: str) -> str:
    """Pick the newest version satisfying an OpenTofu module version constraint ("~> 5.0, != 5.1.2")."""
    clauses: list[tuple[str, str]] = []
    for part in constraint.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(~>|>=|<=|!=|=|>|<)?\s*(\S+)$", part)
        if not m:
            raise ValueError(f"invalid version constraint: {constraint!r}")
        clauses.append((m.group(1) or "", m.group(2)))
    best: tuple[tuple[int, int, int, int, str], str] | None = None
    for text in available:
        v = _parse_version(text)
        if v is None or not all(_matches(v, op, raw) for op, raw in clauses):
            continue
        key = _version_key(v)
        if best is None or key > best[0]:
            best = (key, text)
    if best is None:
        raise ValueError(f"no version matches {constraint!r}")
    return best[1]


def _registry_get(url: str) -> urllib.response.addinfourl:
    req = urllib.request.Request(url, headers={"User-Agent": "yuba/0.1"})
    resp: urllib.response.addinfourl = urllib.request.urlopen(req, timeout=30)
    return resp


def _fetch_registry(parsed: dict[str, str], version: str, cache_dir: Path) -> ResolvedModule:
    host = parsed["host"]
    ns = parsed["namespace"]
    name = parsed["name"]
    provider = parsed["provider"]
    base_url = f"https://{host}/v1/modules/{ns}/{name}/{provider}"
    if version and not _EXACT_RE.match(version.strip()):
        with _registry_get(f"{base_url}/versions") as resp:
            data = json.loads(resp.read().decode("utf-8"))
        available = [
            str(v.get("version", ""))
            for mod in data.get("modules", [])
            if isinstance(mod, dict)
            for v in mod.get("versions", [])
            if isinstance(v, dict)
        ]
        version = select_version(available, version)
    exact = version.strip().lstrip("=").strip() if version else ""
    api_url = f"{base_url}/{exact}/download" if exact else f"{base_url}/download"
    with _registry_get(api_url) as resp:
        dl_url = resp.headers.get("X-Terraform-Get", "")
    if not dl_url:
        raise ValueError(f"registry {api_url} did not return X-Terraform-Get header")
    if dl_url.startswith(("/", "./", "../")):
        dl_url = urllib.parse.urljoin(api_url, dl_url)
    dl_parsed = parse_module_source(dl_url)
    subdir = parsed["subdir"]
    if dl_parsed["subdir"]:
        subdir = f"{dl_parsed['subdir']}/{subdir}".strip("/") if subdir else dl_parsed["subdir"]
    if dl_parsed["kind"] == "git":
        res = _fetch_git(dl_parsed["url"], dl_parsed["ref"], subdir, cache_dir)
    elif dl_parsed["kind"] == "archive":
        res = _fetch_archive(dl_parsed["url"], subdir, cache_dir)
    else:
        raise ValueError(f"registry returned an unsupported download location: {dl_url}")
    res.kind = "registry"
    res.version = exact
    return res


def resolve_module_source(
    source: str,
    *,
    caller_dir: Path,
    root_dir: Path,
    module_key: str = "",
    version: str = "",
    fetch: bool = False,
    cache_dir: Path | None = None,
) -> ResolvedModule:
    """Resolve a module source to a local directory or a placeholder."""
    parsed = parse_module_source(source)
    kind = parsed["kind"]

    if kind == "local":
        target = (caller_dir / parsed["url"]).resolve()
        if target.is_dir():
            return ResolvedModule(local_path=target, source=source, kind="local")
        return ResolvedModule(
            local_path=None,
            source=source,
            kind="remote_placeholder",
            error=f"local module directory not found: {source}",
        )

    # Check .terraform/modules/modules.json first (works completely offline!)
    if module_key:
        tf_cached = _lookup_terraform_modules(root_dir, module_key)
        if tf_cached is not None:
            return ResolvedModule(
                local_path=tf_cached,
                source=source,
                kind="terraform_cache",
                ref=parsed.get("ref", ""),
                subdir=parsed.get("subdir", ""),
                version=version,
            )

    if not fetch:
        return ResolvedModule(
            local_path=None,
            source=source,
            kind="remote_placeholder",
            ref=parsed.get("ref", ""),
            subdir=parsed.get("subdir", ""),
            version=version,
        )

    cdir = cache_dir or CACHE_DIR
    try:
        if kind == "git":
            return _fetch_git(parsed["url"], parsed["ref"], parsed["subdir"], cdir)
        if kind == "archive":
            return _fetch_archive(parsed["url"], parsed["subdir"], cdir)
        if kind == "registry":
            return _fetch_registry(parsed, version, cdir)
        return ResolvedModule(
            local_path=None,
            source=source,
            kind="remote_placeholder",
            error=f"unsupported module source: {source}",
        )
    except Exception as exc:
        return ResolvedModule(
            local_path=None,
            source=source,
            kind="remote_placeholder",
            ref=parsed.get("ref", ""),
            subdir=parsed.get("subdir", ""),
            version=version,
            error=redact_text(str(exc)),
        )


def resolve_root_dir(location: str, *, cache_dir: Path | None = None) -> Path:
    """Turn the CLI `dir` argument into a local directory: a path, or a git/archive URL fetched into the cache.

    Naming a URL is the explicit request to download it; its child modules still follow `--fetch`.
    """
    local = Path(location).expanduser()
    if local.exists():
        if not local.is_dir():
            raise ValueError(f"not a directory: {location}")
        return local.resolve()
    parsed = parse_module_source(location)
    cdir = cache_dir or CACHE_DIR
    if parsed["kind"] == "git":
        res = _fetch_git(parsed["url"], parsed["ref"], parsed["subdir"], cdir)
    elif parsed["kind"] == "archive":
        res = _fetch_archive(parsed["url"], parsed["subdir"], cdir)
    else:
        raise ValueError(f"directory not found and not a git or archive URL: {redact_text(location)}")
    if res.local_path is None:
        raise ValueError(res.error or f"could not resolve {location}")
    return res.local_path
