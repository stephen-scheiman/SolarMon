from datetime import datetime, timedelta, timezone

from solarmon.decoder import decode_packet
from solarmon.hub import Hub

T0 = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
INV = "<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,{mode},{err},00,528,076,000>"
CC = "<02,3,00,05,03,100,002,06,03,000,{mode},534,0005,00>"
BM = "<04,4,0221,0002,0002,{xid},{xval},534,047,000,{status},08>"


def pkt(t, inv_mode="02", err="000", cc_mode="02", xid="08", xval="00100", status="00", with_cc=True):
    payload = "[0090EA-E0FC3F]" + INV.format(mode=inv_mode, err=err)
    if with_cc:
        payload += CC.format(mode=cc_mode)
    payload += BM.format(xid=xid, xval=xval, status=status)
    return decode_packet(payload, T0 + timedelta(seconds=t), "192.168.68.101")


def kinds(events):
    return [e.kind for e in events]


def test_first_packet_detects_devices():
    hub = Hub()
    ev = hub.ingest(pkt(0))
    assert kinds(ev) == ["device_detected"] * 3
    assert sorted(hub.devices) == [1, 2, 4]
    assert hub.mac == "0090EA-E0FC3F"


def test_mode_changes():
    hub = Hub()
    hub.ingest(pkt(0))
    assert hub.ingest(pkt(1)) == []
    ev = hub.ingest(pkt(2, cc_mode="03"))
    assert kinds(ev) == ["mode_change"]
    assert "Bulk → Absorb" in ev[0].description and ev[0].port == 2
    ev = hub.ingest(pkt(3, inv_mode="90"))
    assert ev[0].severity == "error" and "Inverter Error" in ev[0].description


def test_error_set_and_cleared():
    hub = Hub()
    hub.ingest(pkt(0))
    ev = hub.ingest(pkt(1, err="132"))
    assert kinds(ev) == ["error_set", "error_set"]
    assert {e.description.split("— ")[1] for e in ev} == {"Over Temp", "Backfeed"}
    ev = hub.ingest(pkt(2, err="004"))
    assert kinds(ev) == ["error_cleared"] and "Backfeed" in ev[0].description


def test_fndc_values_accumulate_with_sign():
    hub = Hub()
    hub.ingest(pkt(0, xid="08", xval="00100"))
    hub.ingest(pkt(1, xid="77", xval="01494"))
    hub.ingest(pkt(2, xid="72", xval="00050"))  # net input Ah again, now negative
    vals = hub.fndc_values[4]
    assert vals["todays_net_input_ah"].value == -50
    assert vals["cf_corrected_net_battery_kwh"].value == -14.94


def test_fndc_charge_params_event():
    hub = Hub()
    hub.ingest(pkt(0))
    ev = hub.ingest(pkt(1, status="01"))
    assert kinds(ev) == ["charge_params"]


def test_stale_and_back_online():
    hub = Hub(stale_after=timedelta(seconds=10))
    hub.ingest(pkt(0))
    hub.ingest(pkt(1, with_cc=False))
    assert hub.check_stale(T0 + timedelta(seconds=5)) == []
    ev = hub.check_stale(T0 + timedelta(seconds=10.5))
    assert [(e.kind, e.port) for e in ev] == [("device_offline", 2)]
    assert hub.check_stale(T0 + timedelta(seconds=10.8)) == []  # only reported once
    ev = hub.ingest(pkt(13))
    assert ("device_online", 2) in [(e.kind, e.port) for e in ev]


def test_ignored_and_rate_and_snapshot():
    hub = Hub()
    hub.ingest(decode_packet(" 9:15:42 Post 204 1.2.3.4 obpre.net/Pg duration 381 Timeout 15", T0))
    for i in range(5):
        hub.ingest(pkt(i))
    assert hub.ignored_packets == 1 and hub.data_packets == 5
    assert hub.packet_rate() == 1.0
    snap = hub.snapshot(T0 + timedelta(seconds=5))
    assert [d["port"] for d in snap["devices"]] == [1, 2, 4]
    assert snap["battery_monitor_values"][4]["todays_net_input_ah"]["value"] == 100
