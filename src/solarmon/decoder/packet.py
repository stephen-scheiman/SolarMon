"""Framing for one MATE3s UDP datagram.

Observed format:  [0090EA-XXXXXX]<record><record>...
Each <record> is comma-separated, starting with HUB port and device type.

The MATE3s also sends plain-text debug lines on the same port (cloud uploads, config
file access). Those are classified as 'mate_log' and otherwise ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .charge_controller import decode_charge_controller
from .common import DecodeError, Reading
from .flexnet_dc import decode_flexnet_dc
from .inverter import decode_fx, decode_radian

_MAC_RE = re.compile(r"^\s*\[([^\]]*)\]")
_GROUP_RE = re.compile(r"<([^<>]*)>")
# MATE3s debug output seen on the data port:
#   ' 9:15:42 Post 204 150.171.109.150 obpre.net/Pg duration 381 Timeout 15'  (cloud upload)
#   'Open(config.xml,w) -> 7074a9d0 [925189187]'                              (file access)
_MATE_LOG_RE = re.compile(r"^\s*(\d{1,2}:\d{2}:\d{2}\s|[A-Za-z]\w*\()")

DECODERS: dict[int, Callable[[list[str], datetime], Reading]] = {
    2: decode_fx,
    3: decode_charge_controller,
    4: decode_flexnet_dc,
    5: decode_fx,  # FXR uses the FX record layout
    6: decode_radian,
}


@dataclass
class Packet:
    received_at: datetime
    source_ip: str | None
    payload: str
    kind: str  # 'data' | 'mate_log' | 'unknown'
    mac: str | None = None
    readings: list[Reading] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.kind == "mate_log":
            return "ignored"
        if self.kind == "unknown":
            return "error"
        if self.errors:
            return "partial" if self.readings else "error"
        return "decoded"

    def to_dict(self) -> dict:
        return {
            "received_at": self.received_at.isoformat(),
            "source_ip": self.source_ip,
            "kind": self.kind,
            "status": self.status,
            "mac": self.mac,
            "readings": [r.to_dict() for r in self.readings],
            "errors": self.errors,
            "payload": self.payload if self.kind != "data" else None,
        }


def decode_record(text: str, received_at: datetime) -> Reading:
    raw = text.split(",")
    if len(raw) < 2 or not raw[1].strip().isdigit():
        raise DecodeError(f"record has no device type: {text!r}")
    dtype = int(raw[1])
    decoder = DECODERS.get(dtype)
    if decoder is None:
        raise DecodeError(f"unknown device type {dtype} on port {raw[0].strip()}")
    return decoder(raw, received_at)


def decode_packet(payload: str, received_at: datetime, source_ip: str | None = None) -> Packet:
    """Decode a datagram. Never raises: problems are reported in Packet.errors."""
    groups = _GROUP_RE.findall(payload)
    if not groups:
        kind = "mate_log" if _MATE_LOG_RE.match(payload) else "unknown"
        pkt = Packet(received_at, source_ip, payload, kind)
        if kind == "unknown":
            pkt.errors.append("unrecognised payload")
        return pkt

    m = _MAC_RE.match(payload)
    pkt = Packet(received_at, source_ip, payload, "data", mac=m.group(1) if m else None)
    for g in groups:
        try:
            pkt.readings.append(decode_record(g, received_at))
        except DecodeError as e:
            pkt.errors.append(str(e))
        except Exception as e:  # defensive: a bad record must not stop the stream
            pkt.errors.append(f"unexpected {type(e).__name__} decoding <{g}>: {e}")
    return pkt
