from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import ClassVar


class DecodeError(ValueError):
    """A device record could not be decoded."""


def digit_checksum(fields: list[str]) -> int:
    """OutBack's 'simple additive checksum': the sum of every decimal digit."""
    return sum(int(ch) for f in fields for ch in f if ch.isdigit()) % 1000


def take_fields(raw: list[str], expected: int, device: str) -> list[str]:
    """Return the record's data fields.

    The MATE3s UDP stream sends records without a checksum; the SD-card format in the
    application note appends one. Accept both, and verify the checksum when present.
    """
    n = len(raw)
    if n == expected:
        return raw
    if n == expected + 1:
        body, cs = raw[:-1], raw[-1].strip()
        if not cs.isdigit():
            raise DecodeError(f"{device}: checksum field {cs!r} is not a number")
        want = digit_checksum(body)
        if int(cs) != want:
            raise DecodeError(f"{device}: checksum mismatch (got {int(cs):03d}, computed {want:03d})")
        return body
    raise DecodeError(f"{device}: expected {expected} fields, got {n}")


def to_ints(raw: list[str], device: str) -> list[int]:
    out = []
    for i, s in enumerate(raw):
        s = s.strip()
        if not s.isdigit():
            raise DecodeError(f"{device}: field {i} {s!r} is not a number")
        out.append(int(s))
    return out


def tenths(v: int) -> float:
    return round(v / 10, 1)


@dataclass(kw_only=True)
class Reading:
    """Base for one decoded device record."""

    kind: ClassVar[str] = "reading"

    received_at: datetime
    port: int
    device_type: int
    model: str
    decode_warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["kind"] = self.kind
        d["received_at"] = self.received_at.isoformat()
        return d
