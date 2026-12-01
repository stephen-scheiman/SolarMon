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


def stale_ticks(hub, start, end):
    """Run the once-a-second stale check like the app's ticker does."""
    ev = []
    t = start
    while t <= end:
        ev += hub.check_stale(T0 + timedelta(seconds=t))
        t += 1
    return ev


def test_short_stream_pause_is_one_event():
    hub = Hub(stale_after=timedelta(seconds=10))
    hub.ingest(pkt(0))
    assert stale_ticks(hub, 1, 19) == []  # no per-device offline events
    assert all(not d.online for d in hub.devices.values())
    ev = hub.ingest(pkt(20))
    assert [(e.kind, e.port, e.description) for e in ev] == [
        ("stream_paused", None, "Data stream paused for 20 s (no data from any device)")
    ]
    assert all(d.online for d in hub.devices.values())


def test_long_stream_outage_reports_stop_then_resume():
    hub = Hub(stale_after=timedelta(seconds=10))
    hub.ingest(pkt(0))
    ev = stale_ticks(hub, 1, 300)
    assert [(e.kind, e.description) for e in ev] == [
        ("stream_stopped", "Data stream stopped: no data from any device for 1 min")
    ]
    ev = hub.ingest(pkt(725))
    assert [(e.kind, e.description) for e in ev] == [("stream_resumed", "Data stream resumed after 12 min 5 s")]


def test_gap_seen_only_on_resume_still_logged():
    # Mac asleep: the stale check never ran during the gap
    hub = Hub(stale_after=timedelta(seconds=10))
    hub.ingest(pkt(0))
    assert kinds(hub.ingest(pkt(900))) == ["stream_paused"]


def test_device_missing_after_stream_resumes_gets_its_own_event():
    hub = Hub(stale_after=timedelta(seconds=10))
    hub.ingest(pkt(0))
    stale_ticks(hub, 1, 19)
    hub.ingest(pkt(20, with_cc=False))  # the charge controller doesn't come back
    ev = []
    for t in range(21, 33):
        hub.ingest(pkt(t, with_cc=False))
        ev += hub.check_stale(T0 + timedelta(seconds=t))
    assert [(e.kind, e.port) for e in ev] == [("device_offline", 2)]


def test_collector_mode_ignores_link_delays_but_not_missing_devices():
    hub = Hub(stale_after=timedelta(seconds=10), wall_clock_events=False)
    hub.ingest(pkt(0))
    # the collector's link is down for 5 minutes: devices grey out, nothing is logged
    assert stale_ticks(hub, 1, 300) == []
    assert all(not d.online for d in hub.devices.values())
    # the buffered seconds then arrive in a burst: no gap in packet time, so no pause event
    ev = []
    for t in range(1, 300):
        ev += hub.ingest(pkt(t))
    assert ev == [] and all(d.online for d in hub.devices.values())
    # a controller that really disappears while the others keep reporting is still logged
    for t in range(300, 315):
        hub.ingest(pkt(t, with_cc=False))
    ev = hub.check_stale(T0 + timedelta(seconds=316))
    assert [(e.kind, e.port) for e in ev] == [("device_offline", 2)]
    # and a real gap in the MATE3s stream (packet time) is still one pause event
    assert kinds(hub.ingest(pkt(340))) == ["stream_paused", "device_online"]  # the controller is back too


def test_default_ignores_brief_mate3s_drops():
    """The MATE3s drops off the network for 3-20 s now and then; by default those log nothing
    and leave the devices online. A 40 s pause is still one event."""
    hub = Hub()
    hub.ingest(pkt(0))
    assert stale_ticks(hub, 1, 19) == []
    assert all(d.online for d in hub.devices.values())
    assert hub.ingest(pkt(20)) == []
    ev = stale_ticks(hub, 21, 59) + hub.ingest(pkt(60))
    assert [(e.kind, e.description) for e in ev] == [
        ("stream_paused", "Data stream paused for 40 s (no data from any device)")
    ]
