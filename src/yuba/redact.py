"""Defense-in-depth redaction: scrubs secrets the HCL author did not mark `sensitive`.

Works on output values only (graph payload, HTML, diagnostics, recent list). Evaluated `TValue`s and their
`refs` stay untouched, so value-flow edges never depend on what is redacted here.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode

if TYPE_CHECKING:
    from yuba.values import TValue

REDACTED = "(sensitive)"

# ---------------------------------------------------------------------------
# Key names
# ---------------------------------------------------------------------------

_SECRET_WORDS = frozenset(
    "password passwords passwd pwd passphrase passphrases secret secrets token tokens credential credentials "
    "htpasswd dsn apikey apikeys sshkey privatekey dockerconfigjson dockercfg".split()
)
_SECRET_WORD_SUFFIXES = ("password", "passwd", "passphrase", "secret", "apikey")
_SECRET_PHRASES = re.compile(
    r"(?:^|_)(?:access_key|account_key|api_key|auth_header|auth_key|basic_auth|connection_string|customer_key"
    r"|encryption_key|license_key|master_key|private_key|secret_key|shared_key|signing_key)s?(?:_|$)"
)
_SECRET_LAST_WORDS = frozenset({"pass", "authorization"})

# A name ending in one of these describes a secret (its ARN, id, name, lifetime, …) instead of holding it.
_DESCRIPTIVE_LAST_WORDS = frozenset(
    "id ids arn arns name names type types version versions enabled disabled required length size bits count "
    "policy policies ttl expiry expiration expires validity unit units period timeout days hours minutes seconds "
    "description path paths file files filename endpoint url uri alias prefix suffix format algorithm spec usage "
    "status mode region rotation ref refs reference references valuefrom from scopes audience issuer age prevention limit namespace namespaces "
    "encryption driver store class provider role group account user username usr email host port".split()
)
_NOT_SECRET_NAMES = frozenset(
    "http_tokens max_tokens max_token creation_token client_token client_request_token idempotency_token".split()
)

_WORD_SPLIT = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _words(name: str) -> list[str]:
    return [w.lower() for w in _WORD_SPLIT.split(name) if w]


def _is_descriptive_key(name: str) -> bool:
    words = _words(name)
    return bool(words) and words[-1] in _DESCRIPTIVE_LAST_WORDS


def is_secret_key(name: str) -> bool:
    """True when an attribute, variable, map key or output name says that its value is a secret."""
    words = _words(name)
    if not words or words[-1] in _DESCRIPTIVE_LAST_WORDS:
        return False
    joined = "_".join(words)
    if joined in _NOT_SECRET_NAMES:
        return False
    if words[-1] in _SECRET_LAST_WORDS:
        return True
    if any(w in _SECRET_WORDS or w.endswith(_SECRET_WORD_SUFFIXES) for w in words):
        return True
    return _SECRET_PHRASES.search(joined) is not None


_TYPE_SECRET_ATTRS: dict[str, frozenset[str]] = {
    "aws_secretsmanager_secret_version": frozenset({"secret_string", "secret_binary"}),
    "random_password": frozenset({"result", "bcrypt_hash"}),
    "tls_private_key": frozenset({"private_key_pem", "private_key_openssh", "private_key_pkcs8"}),
    "kubernetes_secret": frozenset({"data", "binary_data", "string_data"}),
    "kubernetes_secret_v1": frozenset({"data", "binary_data", "string_data"}),
    "vault_generic_secret": frozenset({"data_json"}),
    "vault_kv_secret": frozenset({"data_json"}),
    "vault_kv_secret_v2": frozenset({"data_json"}),
    "vault_approle_auth_backend_login": frozenset({"secret_id"}),
    "google_secret_manager_secret_version": frozenset({"secret_data"}),
    "azurerm_key_vault_secret": frozenset({"value"}),
    "github_actions_secret": frozenset({"plaintext_value", "encrypted_value"}),
}


def secret_attrs(resource_type: str, attributes: dict[str, Any], name: str = "") -> frozenset[str]:
    """Attributes (or nested blocks) that hold a secret because of the resource type, whatever their name.

    `attributes` are plain values; `name` is the resource label.
    """
    if resource_type == "helm_release":
        return frozenset({"set_sensitive"})
    if resource_type == "aws_ssm_parameter":
        ptype = attributes.get("type")
        segments = [*str(attributes.get("name") or "").split("/"), name]
        if ptype in ("String", "StringList") and not any(is_secret_key(s) for s in segments):
            return frozenset()
        return frozenset({"value"})
    return _TYPE_SECRET_ATTRS.get(resource_type, frozenset())


# ---------------------------------------------------------------------------
# Text patterns
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|dt|rt|cbt|ptt|ft|soat|agent)-[A-Za-z0-9_.-]{10,}"
    r"|xox[abeprs]-[A-Za-z0-9-]{8,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|whsec_[A-Za-z0-9+/=]{16,}"
    r"|(?<![A-Za-z0-9])sk-(?:ant|proj)-[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|(?<![A-Za-z0-9])npm_[A-Za-z0-9]{30,}"
    r"|(?<![A-Za-z0-9])hvs\.[A-Za-z0-9_-]{16,}"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*",
    re.DOTALL,
)
_SLACK_HOOK_RE = re.compile(r"(hooks\.slack\.com/(?:services|workflows)/)[A-Za-z0-9_/-]+")
_AUTH_SCHEME_RE = re.compile(r"\b(bearer|basic)(\s+)(?=[A-Za-z._~+/=-]*\d)[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
# The second branch accepts an unescaped "/" inside a password, but not `host:443/path@x`.
_URL_USERINFO_RE = re.compile(r"(?<=://)(?:[^\s/?#\"'<>]+|[^\s:/?#@\"'<>]+:(?!\d{1,5}[/?#])[^\s@\"'<>]+)@")
_VALUE = r"(\\+\"[^\"]*\"|\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s\"';&]+)"
_ASSIGN_RE = re.compile(r"(?<![\w.-])([A-Za-z_][\w.-]*)(\\*[\"']?[ \t]*(?:=(?![=>~])|:(?=[\s\"'\\]))[ \t]*)" + _VALUE)
_OPTION_RE = re.compile(r"(?<![\w-])(--)([A-Za-z][\w-]*)(\s+)(?!-)" + _VALUE)
_OPTIONAL_DEFAULT_RE = re.compile(r"(?<![\w-])([A-Za-z_][\w-]*)(\s*=\s*optional\([^\"\n]*)\"(?:[^\"\\]|\\.)*\"")
# YAML block scalar (`password: |` plus indented lines) and the data of a Kubernetes Secret manifest.
_YAML_BLOCK_RE = re.compile(r"^([ \t]*)((?:- )?[\w.-]+)(:[ \t]*)[|>][+-]?\d?[ \t]*\n(?:\1[ \t]+\S.*(?:\n|\Z)|[ \t]*\n)+", re.MULTILINE)
_YAML_SECRET_KIND_RE = re.compile(r"^kind:[ \t]*[\"']?Secret[\"']?[ \t]*$", re.MULTILINE)
_YAML_SECRET_DATA_RE = re.compile(r"^((?:data|stringData):)[ \t]*\n(?:[ \t]+\S.*(?:\n|\Z)|[ \t]*\n)+", re.MULTILINE)
# Right-hand sides that name a value instead of being one: shell/HCL references and type constraints.
_REFERENCE_RE = re.compile(
    r"\$|\{\}|\[\]|%\{|\{\{|<unknown|\(sensitive\)|arn:|(?:var|local|module|data|each|path)\."
    r"|(?:string|number|bool|any|null|list|map|set|object|tuple|optional|true|false|none)\b(?![-.])",
    re.IGNORECASE,
)


def _redact_userinfo(m: re.Match[str]) -> str:
    userinfo = m.group(0)[:-1]
    if REDACTED in userinfo:
        return m.group(0)
    user, sep, password = userinfo.partition(":")
    if sep:
        return m.group(0) if not password or re.fullmatch(r"\$\{?\w+\}?", password) else f"{REDACTED}@"
    # `ssh://git@host` is a plain login name; over http(s) a lone user part is usually a token.
    is_http = m.string[max(0, m.start() - 8) : m.start()].lower().endswith(("http://", "https://"))
    return f"{REDACTED}@" if is_http and not user.startswith("$") else m.group(0)


def _quoted_like(value: str) -> str:
    m = re.match(r"\\*[\"']", value)
    if not m:
        return REDACTED
    return f"{m.group(0)}{REDACTED}{m.group(0) if m.group(0)[0] == chr(92) else value[-1]}"


def _redact_assignment(key: str, value: str) -> str | None:
    bare = value.strip("\\\"'")
    if not bare or not is_secret_key(key) or _REFERENCE_RE.match(bare):
        return None
    return _quoted_like(value)


def _assignment_sub(m: re.Match[str]) -> str:
    new = _redact_assignment(m.group(1), m.group(3))
    return m.group(0) if new is None else f"{m.group(1)}{m.group(2)}{new}"


def _option_sub(m: re.Match[str]) -> str:
    new = _redact_assignment(m.group(2), m.group(4))
    return m.group(0) if new is None else f"--{m.group(2)}{m.group(3)}{new}"


def _optional_default_sub(m: re.Match[str]) -> str:
    return f'{m.group(1)}{m.group(2)}"{REDACTED}"' if is_secret_key(m.group(1)) else m.group(0)


def _yaml_block_sub(m: re.Match[str]) -> str:
    return f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}\n" if is_secret_key(m.group(2)) else m.group(0)


def redact_text(text: str) -> str:
    """Scrub keys, tokens, URL credentials and `password=…` assignments inside free text."""
    if len(text) < 6:
        return text
    out = _TOKEN_RE.sub(REDACTED, text)
    if "://" in out:
        out = _URL_USERINFO_RE.sub(_redact_userinfo, out)
        out = _SLACK_HOOK_RE.sub(rf"\1{REDACTED}", out)
    if "optional(" in out:
        out = _OPTIONAL_DEFAULT_RE.sub(_optional_default_sub, out)
    if "\n" in out and ":" in out:
        out = _YAML_BLOCK_RE.sub(_yaml_block_sub, out)
        if _YAML_SECRET_KIND_RE.search(out):
            out = _YAML_SECRET_DATA_RE.sub(rf"\1 {REDACTED}\n", out)
    out = _AUTH_SCHEME_RE.sub(rf"\1\2{REDACTED}", out)
    if "=" in out or ":" in out:
        out = _ASSIGN_RE.sub(_assignment_sub, out)
    if "--" in out:
        out = _OPTION_RE.sub(_option_sub, out)
    return out


def clean_source_url(source: str) -> str:
    """A module or repository location without credentials: no userinfo secret, only the `ref`/`depth` query."""
    base, sep, query = source.strip().partition("?")
    if "://" in base:

        def _strip(m: re.Match[str]) -> str:
            user = m.group(0)[:-1].partition(":")[0]
            is_http = m.string[: m.start()].lower().endswith(("http://", "https://"))
            return "" if is_http or not user else f"{user}@"

        base = _URL_USERINFO_RE.sub(_strip, base)
    if sep:
        kept = [(k, v) for k, v in parse_qsl(query) if k in ("ref", "depth")]
        base += f"?{urlencode(kept, safe='/')}" if kept else ""
    return redact_text(base)


# ---------------------------------------------------------------------------
# Plain (JSON-like) values
# ---------------------------------------------------------------------------

# Called with the dotted path and the original value of everything that was hidden completely.
OnRedact = Callable[[str, Any], None]

_BASE64_RE = re.compile(r"[A-Za-z0-9+/\s]{24,}={0,2}\s*")
_KEY_REFERENCE_RE = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}|mrk-[0-9a-f]+|alias/\S+|projects/\S+")
_API_AUTHORIZATION = frozenset({"NONE", "AWS_IAM", "CUSTOM", "COGNITO_USER_POOLS", "JWT"})
_PAIR_VALUE_KEYS = frozenset({"value", "values", "default", "default_value", "string_value"})


def is_unknown_marker(value: str) -> bool:
    return value.startswith("<unknown") and value.endswith(">")


def _holds_no_secret(value: Any, key: str, *, strict: bool) -> bool:
    """Values under a secret name that are not secrets: references, flags, nothing at all.

    Unless `strict`, containers may also hold descriptive entries, e.g. ECS `secrets = [{name, valueFrom}]`.
    """
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        if value in ("", "true", "false") or is_unknown_marker(value) or value.startswith("arn:"):
            return True
        words = _words(key)
        if words and words[-1] == "authorization" and value in _API_AUTHORIZATION:
            return True
        return words[-2:] in (["encryption", "key"], ["master", "key"]) and _KEY_REFERENCE_RE.fullmatch(value) is not None
    if isinstance(value, dict):
        if not strict and "secret_name" in {"_".join(_words(str(k))) for k in value}:
            return True  # points to a Kubernetes secret, e.g. `volume { secret { secret_name = … } }`
        return all(
            _holds_no_secret(v, str(k), strict=strict)
            or (not strict and not isinstance(v, (dict, list)) and _is_descriptive_key(str(k)))
            for k, v in value.items()
        )
    if isinstance(value, list):
        return all(_holds_no_secret(v, key, strict=strict) for v in value)
    return False


def _redact_string(text: str) -> str:
    stripped = text.strip()
    if stripped[:1] in ("{", "[") and stripped[-1:] in ("}", "]"):
        try:
            data = json.loads(stripped)
            clean = redact_value(data)
            if clean != data:
                return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, RecursionError):
            pass
    out = redact_text(text)
    if out == text and len(text) >= 24 and _BASE64_RE.fullmatch(text):
        try:
            decoded = base64.b64decode("".join(text.split()), validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return out
        if _redact_string(decoded) != decoded:
            return REDACTED
    return out


def redact_value(
    value: Any,
    key: str = "",
    *,
    force: bool = False,
    path: str = "",
    on_redact: OnRedact | None = None,
) -> Any:
    """Copy of a JSON-like value without secrets.

    `key` is the name the value is stored under, `force` marks it secret regardless of the name.
    A string that only lost a part is reported as `<path>.*`.
    """
    if value == REDACTED:
        if on_redact:
            on_redact(path, None)
        return value
    if (force or is_secret_key(key)) and not _holds_no_secret(value, key, strict=force):
        if on_redact:
            on_redact(path, value)
        return REDACTED
    if isinstance(value, str):
        out = value if is_unknown_marker(value) else _redact_string(value)
        if on_redact and REDACTED in out:
            on_redact(path if out == REDACTED else f"{path}.*", None)
        return out
    if isinstance(value, dict):
        # {name = "DB_PASSWORD", value = "…"}, unless the value is only the place to read it from (CodeBuild).
        label = value.get("name") or value.get("key")
        pair = (
            isinstance(label, str)
            and is_secret_key(label)
            and value.get("type") not in ("PARAMETER_STORE", "SECRETS_MANAGER")
        )
        is_k8s_secret = value.get("kind") == "Secret"
        return {
            redact_text(str(k)): redact_value(
                v,
                str(k),
                force=(pair and str(k) in _PAIR_VALUE_KEYS) or (is_k8s_secret and str(k) in ("data", "stringData")),
                path=f"{path}.{k}" if path else str(k),
                on_redact=on_redact,
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(v, path=path, on_redact=on_redact) for v in value]
    return value


# ---------------------------------------------------------------------------
# Evaluated configurations
# ---------------------------------------------------------------------------


# Entries that commonly sit next to the password in a `credentials` object.
_LOGIN_CONTEXT_KEYS = frozenset({"username", "user", "host", "hostname", "port", "engine", "database", "dbname"})


def _scalars(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() not in _LOGIN_CONTEXT_KEYS and not _is_descriptive_key(str(k)):
                yield from _scalars(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _scalars(v)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value)
        if text and text != REDACTED and not is_unknown_marker(text):
            yield text


def _named_secrets(value: Any, key: str) -> Iterable[str]:
    """Scalars whose own name is secret; `username` inside `credentials = {…}` is not one of them."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _named_secrets(v, str(k))
    elif is_secret_key(key):
        yield from _scalars(value)


def _is_distinctive(secret: str) -> bool:
    """Long and varied enough to be replaced wherever it occurs (`postgres` or `my-app-prod` are not)."""
    classes = (str.islower, str.isupper, str.isdigit)
    return len(secret) >= 8 and sum(any(test(c) for c in secret) for test in classes) >= 2


def _alternation(literals: Iterable[str]) -> re.Pattern[str] | None:
    ordered = sorted(set(literals), key=lambda s: (-len(s), s))
    return re.compile("|".join(map(re.escape, ordered))) if ordered else None


class Redactor:
    """Redaction for one evaluated configuration.

    Beyond names and patterns it follows a secret to where it is used: values derived from a secret-named
    variable, local or attribute lose that secret (or everything, when it is no longer recognisable).
    """

    _MIN_PARTIAL = 4  # shorter secrets hide the whole value instead of being cut out of it

    def __init__(self) -> None:
        self._by_ref: dict[str, set[str]] = {}
        self._scalar_refs: set[str] = set()
        self._literals: set[str] = set()
        self._diagnostic_literals: set[str] = set()
        self._secret_addresses: set[str] = set()

    # -- learning ----------------------------------------------------------

    def learn(self, ref: str, key: str, tv: TValue, *, force: bool = False) -> None:
        """Remember the secrets stored in `tv` (named `key`) that other values reach through `ref`."""
        self._learn_marked(tv)
        raw = _plain(tv)

        def _found(_path: str, original: Any) -> None:
            if original is None:
                return
            self._by_ref.setdefault(ref, set()).update(_scalars(original))
            if ref.startswith(("var:", "local:")) and not isinstance(original, (dict, list)) and original is raw:
                self._scalar_refs.add(ref)

        redact_value(raw, key, force=force, on_redact=_found)
        named = set(_named_secrets(raw, key))
        self._diagnostic_literals.update(s for s in named if len(s) >= self._MIN_PARTIAL)
        self._literals.update(s for s in named if _is_distinctive(s) and not _holds_no_secret(s, key, strict=True))

    def _learn_marked(self, tv: TValue) -> None:
        if tv.sensitive:
            self._diagnostic_literals.update(
                s for s in _scalars(_plain(tv, reveal_marked=True)) if len(s) >= self._MIN_PARTIAL
            )
        elif isinstance(tv.val, dict):
            for v in tv.val.values():
                self._learn_marked(v)
        elif isinstance(tv.val, tuple):
            for v in tv.val:
                self._learn_marked(v)

    def add_secret_address(self, address: str) -> None:
        """A variable marked `sensitive`: diagnostics about it must not quote its value."""
        self._secret_addresses.add(address)

    # -- values ------------------------------------------------------------

    def _untaint(self, value: Any, own: frozenset[str], inherited: frozenset[str]) -> Any:
        if value is None or isinstance(value, bool):
            return value
        text = str(value)
        secrets = {s for r in own | inherited for s in self._by_ref.get(r, ())}
        if not secrets:
            return value
        if text in secrets:
            return REDACTED
        cut = _alternation(s for s in secrets if len(s) >= self._MIN_PARTIAL)
        out = cut.sub(REDACTED, text) if cut else text
        if out != text:
            return out
        # Derived from a secret but unrecognisable (encoded, hashed, truncated): hide it like OpenTofu would.
        return REDACTED if own & self._scalar_refs else value

    def raw(self, tv: TValue, inherited: frozenset[str] = frozenset()) -> Any:
        if tv.sensitive or tv.unknown:
            return tv.to_raw()
        refs = inherited | tv.refs
        if isinstance(tv.val, tuple):
            return [self.raw(v, refs) for v in tv.val]
        if isinstance(tv.val, dict):
            return {str(k): self.raw(v, refs) for k, v in tv.val.items()}
        return self._untaint(tv.val, tv.refs, inherited)

    def value(self, tv: TValue, key: str, *, force: bool = False, path: str = "", on_redact: OnRedact | None = None) -> Any:
        if tv.has_sensitive():
            if on_redact:
                on_redact(path, None)
            return REDACTED
        return redact_value(self.raw(tv), key, force=force, path=path, on_redact=on_redact)

    def binding(self, name: str, tv: TValue) -> dict[str, Any]:
        """`value`, `display` and `sensitive` of a variable, local or output."""
        value = self.value(tv, name)
        display = tv.display() if tv.unknown else display_text(value)
        return {"value": value, "display": display, "sensitive": value == REDACTED}

    # -- text --------------------------------------------------------------

    def diagnostics(self, messages: list[str]) -> list[str]:
        """Scrub evaluator messages: `var.db_password: unresolved identifier 'hunter2'` quotes the value."""
        quoted: set[str] = set()
        for msg in messages:
            head, sep, tail = msg.partition(": ")
            if sep and self._names_secret(head):
                quoted.update(q for q in re.findall(r"'([^']*)'|\"([^\"]*)\"", tail) for q in q if len(q) >= 3)
        cut = _alternation(self._diagnostic_literals | self._literals | quoted)
        return [redact_text(cut.sub(REDACTED, msg) if cut else msg) for msg in messages]

    def _names_secret(self, address: str) -> bool:
        base = re.sub(r"\[[^\]]*\]", "", address)
        return base in self._secret_addresses or is_secret_key(base.rsplit(".", 1)[-1])

    def payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Last pass over the finished graph: every remaining string, including addresses and map keys."""
        dump = json.dumps(payload, ensure_ascii=False)
        cut = _alternation(s for s in self._literals if json.dumps(s, ensure_ascii=False)[1:-1] in dump)
        cache: dict[str, str] = {}
        aliases: dict[str, str] = {}
        alias_re: re.Pattern[str] | None = None

        def _clean(text: str) -> str:
            hit = cache.get(text)
            if hit is None:
                hit = alias_re.sub(lambda m: aliases[m.group(0)], text) if alias_re else text
                hit = redact_text(cut.sub(REDACTED, hit) if cut else hit)
                cache[text] = hit
            return hit

        # Two addresses that differ only in a secret instance key must stay two boxes.
        addresses = [m["path"] for m in payload["modules"]] + [n["id"] for n in payload["nodes"]]
        used = set(addresses)
        for addr in sorted(set(addresses), key=lambda a: (len(a), a)):
            clean = _clean(addr)
            if clean == addr:
                continue
            unique, n = clean, 2
            while unique in used:
                unique, n = f"{clean}#{n}", n + 1
            used.add(unique)
            aliases[addr] = unique
            alias_re = _alternation(aliases)
            cache.clear()

        def _walk(value: Any) -> Any:
            if isinstance(value, str):
                return _clean(value)
            if isinstance(value, dict):
                return {_clean(k): _walk(v) for k, v in value.items()}
            if isinstance(value, list):
                return [_walk(v) for v in value]
            return value

        out: dict[str, Any] = _walk(payload)
        return out


def _plain(tv: TValue, *, reveal_marked: bool = False) -> Any:
    if tv.unknown or (tv.sensitive and not reveal_marked):
        return tv.to_raw()
    if isinstance(tv.val, tuple):
        return [_plain(v, reveal_marked=reveal_marked) for v in tv.val]
    if isinstance(tv.val, dict):
        return {str(k): _plain(v, reveal_marked=reveal_marked) for k, v in tv.val.items()}
    return tv.val


def display_text(raw: Any, max_len: int = 120) -> str:
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, sort_keys=True)
    return text[: max_len - 1] + "…" if len(text) > max_len else text
