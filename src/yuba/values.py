"""Runtime value model with unknown, sensitivity, and value-flow provenance."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from yuba.redact import REDACTED, display_text, redact_value


@dataclass(frozen=True)
class TValue:
    """An evaluated OpenTofu/Terraform value.

    Tracks:
    - val: Python scalar (None, bool, int, float, str) or container (tuple[TValue, ...], dict[str, TValue]).
    - unknown: True when the value is computed/unknown statically.
    - sensitive: True when marked sensitive (propagates and is scrubbed on output).
    - refs: Exact upstream resource/data/var/local/output addresses that produced this value.
    - unknown_ref: Optional (address, attr_path) when this unknown came directly from a resource/data attribute.
    """

    val: Any = None
    unknown: bool = False
    sensitive: bool = False
    refs: frozenset[str] = field(default_factory=frozenset)
    unknown_ref: tuple[str, str] | None = None

    @property
    def is_null(self) -> bool:
        return not self.unknown and self.val is None

    @property
    def is_bool(self) -> bool:
        return not self.unknown and isinstance(self.val, bool)

    @property
    def is_number(self) -> bool:
        return not self.unknown and isinstance(self.val, (int, float)) and not isinstance(self.val, bool)

    @property
    def is_string(self) -> bool:
        return not self.unknown and isinstance(self.val, str)

    @property
    def is_list(self) -> bool:
        return not self.unknown and isinstance(self.val, tuple)

    @property
    def is_map(self) -> bool:
        return not self.unknown and isinstance(self.val, dict)

    def with_refs(self, extra: frozenset[str] | set[str]) -> TValue:
        if not extra:
            return self
        return TValue(
            val=self.val,
            unknown=self.unknown,
            sensitive=self.sensitive,
            refs=self.refs | frozenset(extra),
            unknown_ref=self.unknown_ref,
        )

    def mark_sensitive(self, sensitive: bool = True) -> TValue:
        if self.sensitive == sensitive:
            return self
        return TValue(
            val=self.val,
            unknown=self.unknown,
            sensitive=sensitive,
            refs=self.refs,
            unknown_ref=self.unknown_ref,
        )

    def all_refs(self) -> frozenset[str]:
        """Recursively collect all value-flow refs inside this value."""
        out: set[str] = set(self.refs)
        if not self.unknown:
            if isinstance(self.val, tuple):
                for item in self.val:
                    if isinstance(item, TValue):
                        out.update(item.all_refs())
            elif isinstance(self.val, dict):
                for item in self.val.values():
                    if isinstance(item, TValue):
                        out.update(item.all_refs())
        return frozenset(out)

    def has_unknown(self) -> bool:
        if self.unknown:
            return True
        if isinstance(self.val, tuple):
            return any(isinstance(i, TValue) and i.has_unknown() for i in self.val)
        if isinstance(self.val, dict):
            return any(isinstance(v, TValue) and v.has_unknown() for v in self.val.values())
        return False

    def has_sensitive(self) -> bool:
        if self.sensitive:
            return True
        if isinstance(self.val, tuple):
            return any(isinstance(i, TValue) and i.has_sensitive() for i in self.val)
        if isinstance(self.val, dict):
            return any(isinstance(v, TValue) and v.has_sensitive() for v in self.val.values())
        return False

    def to_raw(self, *, scrub_sensitive: bool = True) -> Any:
        """Convert to plain JSON-serializable Python objects.

        When scrub_sensitive is True (default), sensitive values are ALWAYS replaced
        with REDACTED so secrets never escape the evaluator. Unmarked values that look like
        secrets (key names, tokens, URL credentials) are scrubbed too.
        """
        raw = self._to_raw(scrub_sensitive=scrub_sensitive)
        return redact_value(raw) if scrub_sensitive else raw

    def _to_raw(self, *, scrub_sensitive: bool) -> Any:
        if scrub_sensitive and self.sensitive:
            return REDACTED
        if self.unknown:
            if self.unknown_ref:
                addr, attr = self.unknown_ref
                return f"<unknown:{addr}.{attr}>" if attr else f"<unknown:{addr}>"
            return "<unknown>"
        if isinstance(self.val, tuple):
            return [
                i._to_raw(scrub_sensitive=scrub_sensitive) if isinstance(i, TValue) else i
                for i in self.val
            ]
        if isinstance(self.val, dict):
            return {
                str(k): (v._to_raw(scrub_sensitive=scrub_sensitive) if isinstance(v, TValue) else v)
                for k, v in self.val.items()
            }
        return self.val

    def to_canonical(self) -> Any:
        """Canonical representation for OpenTofu oracle comparison."""
        if self.sensitive:
            return {"__sensitive__": True}
        if self.unknown:
            return {"__unknown__": True}
        if isinstance(self.val, bool) or self.val is None:
            return self.val
        if isinstance(self.val, float):
            if self.val.is_integer():
                return int(self.val)
            return round(self.val, 12)
        if isinstance(self.val, int):
            return self.val
        if isinstance(self.val, str):
            return self.val
        if isinstance(self.val, tuple):
            return [
                i.to_canonical() if isinstance(i, TValue) else i
                for i in self.val
            ]
        if isinstance(self.val, dict):
            return {
                str(k): (v.to_canonical() if isinstance(v, TValue) else v)
                for k, v in sorted(self.val.items(), key=lambda kv: str(kv[0]))
            }
        return self.val

    def display(self, max_len: int = 120) -> str:
        if self.sensitive:
            return REDACTED
        if self.unknown:
            if self.unknown_ref:
                addr, attr = self.unknown_ref
                return f"({addr}.{attr})" if attr else f"({addr})"
            return "(known after apply)"
        return display_text(self.to_raw(scrub_sensitive=True), max_len)


NULL_VAL = TValue(val=None)
UNKNOWN_VAL = TValue(unknown=True)


def from_python(
    obj: Any,
    *,
    sensitive: bool = False,
    refs: frozenset[str] = frozenset(),
) -> TValue:
    """Wrap a plain Python value recursively into TValue."""
    if isinstance(obj, TValue):
        out = obj.with_refs(refs)
        return out.mark_sensitive(True) if sensitive else out
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return TValue(val=obj, sensitive=sensitive, refs=refs)
    if isinstance(obj, (list, tuple, set)):
        items = tuple(from_python(i) for i in obj)
        return TValue(val=items, sensitive=sensitive, refs=refs)
    if isinstance(obj, dict):
        mapping = {str(k): from_python(v) for k, v in obj.items()}
        return TValue(val=mapping, sensitive=sensitive, refs=refs)
    return TValue(val=str(obj), sensitive=sensitive, refs=refs)


def to_string(tv: TValue) -> TValue:
    """Coerce a TValue to string following HCL/OpenTofu rules."""
    if tv.unknown:
        return TValue(unknown=True, sensitive=tv.sensitive, refs=tv.all_refs(), unknown_ref=tv.unknown_ref)
    if tv.val is None:
        return TValue(val="null", sensitive=tv.sensitive, refs=tv.refs)
    if isinstance(tv.val, bool):
        return TValue(val="true" if tv.val else "false", sensitive=tv.sensitive, refs=tv.refs)
    if isinstance(tv.val, int):
        return TValue(val=str(tv.val), sensitive=tv.sensitive, refs=tv.refs)
    if isinstance(tv.val, float):
        if tv.val.is_integer():
            return TValue(val=str(int(tv.val)), sensitive=tv.sensitive, refs=tv.refs)
        return TValue(val=f"{tv.val:g}", sensitive=tv.sensitive, refs=tv.refs)
    if isinstance(tv.val, str):
        return tv
    return TValue(
        val=json.dumps(tv.to_raw(scrub_sensitive=False), sort_keys=True),
        sensitive=tv.has_sensitive(),
        refs=tv.all_refs(),
    )


def to_number(tv: TValue) -> TValue:
    """Coerce a TValue to int/float following OpenTofu rules."""
    if tv.unknown:
        return TValue(unknown=True, sensitive=tv.sensitive, refs=tv.all_refs())
    if tv.is_number:
        return tv
    if isinstance(tv.val, str):
        s = tv.val.strip()
        try:
            if "." in s or "e" in s or "E" in s:
                f = float(s)
                return TValue(val=int(f) if f.is_integer() and "." not in s else f, sensitive=tv.sensitive, refs=tv.refs)
            return TValue(val=int(s), sensitive=tv.sensitive, refs=tv.refs)
        except ValueError as exc:
            raise ValueError("cannot convert string to number") from exc
    raise ValueError(f"cannot convert {type(tv.val).__name__} to number")


def to_bool(tv: TValue) -> TValue:
    """Coerce a TValue to bool following OpenTofu rules."""
    if tv.unknown:
        return TValue(unknown=True, sensitive=tv.sensitive, refs=tv.all_refs())
    if isinstance(tv.val, bool):
        return tv
    if isinstance(tv.val, str):
        low = tv.val.lower()
        if low == "true":
            return TValue(val=True, sensitive=tv.sensitive, refs=tv.refs)
        if low == "false":
            return TValue(val=False, sensitive=tv.sensitive, refs=tv.refs)
    raise ValueError(f"cannot convert {type(tv.val).__name__} to bool")


def tvalue_equals(a: TValue, b: TValue) -> TValue:
    """HCL == comparison with unknown and sensitivity propagation."""
    sens = a.sensitive or b.sensitive
    refs = a.refs | b.refs
    if a.unknown or b.unknown:
        return TValue(unknown=True, sensitive=sens, refs=a.all_refs() | b.all_refs())
    if a.val is None and b.val is None:
        return TValue(val=True, sensitive=sens, refs=refs)
    if a.val is None or b.val is None:
        return TValue(val=False, sensitive=sens, refs=refs)
    if isinstance(a.val, bool) != isinstance(b.val, bool):
        return TValue(val=False, sensitive=sens, refs=refs)
    if a.is_number and b.is_number:
        return TValue(val=(a.val == b.val), sensitive=sens, refs=refs)
    if isinstance(a.val, tuple) and isinstance(b.val, tuple):
        if len(a.val) != len(b.val):
            return TValue(val=False, sensitive=a.has_sensitive() or b.has_sensitive(), refs=a.all_refs() | b.all_refs())
        any_unk = False
        all_sens = sens
        all_r = set(refs)
        for x, y in zip(a.val, b.val, strict=True):
            eq = tvalue_equals(x, y)
            all_sens = all_sens or eq.sensitive
            all_r.update(eq.refs)
            if eq.unknown:
                any_unk = True
            elif not eq.val:
                return TValue(val=False, sensitive=all_sens, refs=frozenset(all_r))
        if any_unk:
            return TValue(unknown=True, sensitive=all_sens, refs=frozenset(all_r))
        return TValue(val=True, sensitive=all_sens, refs=frozenset(all_r))
    if isinstance(a.val, dict) and isinstance(b.val, dict):
        if set(a.val.keys()) != set(b.val.keys()):
            return TValue(val=False, sensitive=a.has_sensitive() or b.has_sensitive(), refs=a.all_refs() | b.all_refs())
        any_unk = False
        all_sens = sens
        all_r = set(refs)
        for k in a.val:
            eq = tvalue_equals(a.val[k], b.val[k])
            all_sens = all_sens or eq.sensitive
            all_r.update(eq.refs)
            if eq.unknown:
                any_unk = True
            elif not eq.val:
                return TValue(val=False, sensitive=all_sens, refs=frozenset(all_r))
        if any_unk:
            return TValue(unknown=True, sensitive=all_sens, refs=frozenset(all_r))
        return TValue(val=True, sensitive=all_sens, refs=frozenset(all_r))
    if type(a.val) is type(b.val):
        return TValue(val=(a.val == b.val), sensitive=sens, refs=refs)
    return TValue(val=False, sensitive=sens, refs=refs)


def normalize_number(n: int | float) -> int | float:
    if isinstance(n, float) and n.is_integer() and abs(n) < 1e16:
        return int(n)
    return n
