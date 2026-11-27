from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from solarmon.capture import read_jsonl, read_legacy_log
from solarmon.decoder import (
    BatteryMonitorReading,
    ChargeControllerReading,
    InverterReading,
    decode_packet,
)

T = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures"
LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<02,3,00,05,03,100,002,06,03,000,02,534,0005,00><03,3,00,24,19,067,011,05,03,000,02,533,0022,00>"
    "<04,4,0221,0002,0002,06,00017,534,047,000,00,08>"
)


def test_live_packet_all_devices():
    p = decode_packet(LIVE, T, "192.168.68.101")
    assert p.status == "decoded"
    assert p.mac == "0090EA-E0FC3F"
    assert [type(r) for r in p.readings] == [
        InverterReading,
        ChargeControllerReading,
        ChargeControllerReading,
        BatteryMonitorReading,
    ]
    assert [r.port for r in p.readings] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "line",
    [
        " 9:15:42 Post 204 150.171.109.150 obpre.net/Pg duration   381 Timeout 15\r\n",
        " 9:22:48 Post 204 150.171.109.150 obpre.net/Cu duration   557 Timeout 15\r\n",
        "Open(config.xml,w) -> 7074a9d0 [925189187]\r\n",
        "Open(config.str,w) -> 7074a9d0 [925192313]\r\n",
    ],
)
def test_mate_log_lines_ignored(line):
    p = decode_packet(line, T)
    assert p.kind == "mate_log" and p.status == "ignored" and not p.errors


def test_garbage_is_error_not_exception():
    p = decode_packet("hello", T)
    assert p.status == "error" and p.errors


def test_one_bad_record_keeps_the_rest():
    p = decode_packet("[X]<01,9,1,2,3><02,3,00,05,03,100,002,06,03,000,02,534,0005,00><03,3,00>", T)
    assert p.status == "partial"
    assert len(p.readings) == 1
    assert any("unknown device type 9" in e for e in p.errors)
    assert any("expected 14 fields" in e for e in p.errors)


def test_packet_without_mac_tag():
    p = decode_packet("<02,3,00,05,03,100,002,06,03,000,02,534,0005,00>", T)
    assert p.status == "decoded" and p.mac is None


@settings(max_examples=500)
@given(st.text(alphabet="<>[],0123456789-ABCDEF :\r\n", max_size=200))
def test_decode_never_raises(payload):
    decode_packet(payload, T)


def test_live_capture_fixture_decodes_cleanly():
    packets = [decode_packet(r.payload, r.received_at, r.source_ip) for r in read_jsonl(FIXTURES / "capture_2026-11-27.jsonl")]
    data = [p for p in packets if p.kind == "data"]
    assert len(data) >= 40
    assert all(p.status == "decoded" for p in data), [p.errors for p in data if p.errors]
    assert {r.port for p in data for r in p.readings} == {1, 2, 3, 4}
    assert all(p.status == "ignored" for p in packets if p.kind != "data")


def test_legacy_log_rebuilds_and_decodes():
    path = FIXTURES / "solar_log_2026-08.txt"
    raws = list(read_legacy_log(path))
    assert len(raws) == 121
    for raw in raws:
        p = decode_packet(raw.payload, raw.received_at)
        assert p.status == "decoded", p.errors
        assert [r.port for r in p.readings] == [1, 3, 4]
    assert raws[0].received_at.astimezone().strftime("%Y-%m-%d %H:%M:%S") == "2026-08-08 08:19:31"
