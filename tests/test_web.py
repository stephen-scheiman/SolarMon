import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from solarmon.config import Settings, apply_config
from solarmon.decoder import decode_packet
from solarmon.derived import format_hours, voltage_band
from solarmon.hub import Hub
from solarmon.web.app import create_app
from solarmon.web.trends import Trends
from solarmon.web.view import LiveState, build_view

EXAMPLE = Path(__file__).parent.parent / "config.example.toml"
T0 = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<02,3,00,05,03,100,002,06,03,000,02,534,0005,00><03,3,00,24,19,067,011,05,03,000,02,533,0022,00>"
    "<04,4,0221,0002,0002,08,00039,534,047,000,00,08>"
)
# Generator running: AC mode 02 (AC Use), 240 V on GEN, buying 8 A per leg, charging 5 A
GEN = (
    "[0090EA-E0FC3F]<01,6,02,05,08,00,000,240,121,02,05,08,00,000,241,121,03,000,02,544,076,000>"
    "<04,4,0400,0002,0002,08,00039,544,047,000,00,08>"
)


@pytest.fixture
def settings() -> Settings:
    return apply_config(Settings(), tomllib.loads(EXAMPLE.read_text()))


def live_state(settings, *payloads, start=T0) -> LiveState:
    hub = Hub(names=settings.device_names)
    live = LiveState(hub=hub, settings=settings, trends=Trends())
    for i, p in enumerate(payloads):
        pkt = decode_packet(p, start + timedelta(seconds=i), "192.168.68.101")
        hub.ingest(pkt)
        live.last_sample = live.trends.sample(pkt, settings)
        live.last_sample_at = pkt.received_at
    return live


# ------------------------------------------------------------------ view model
def test_view_solar_and_flows(settings):
    v = build_view(live_state(settings, LIVE), T0 + timedelta(seconds=1))
    names = [(c["name"], c["mode"], c["pv_power_w"]) for c in v["solar"]["controllers"]]
    assert names == [("Shop Panels", "Bulk", 300), ("Post Panels", "Bulk", 1273)]
    assert v["solar"]["total_pv_w"] == 1573
    assert v["solar"]["kwh_today"] == 1.3
    flows = {f["id"]: f for f in v["flows"]}
    # Charge controllers feed the inverter; the inverter-battery line is the shunt's measured power
    assert flows["cc2-inverter"]["watts"] == 299 and flows["cc2-inverter"]["kind"] == "solar"
    assert (flows["cc2-inverter"]["from"], flows["cc2-inverter"]["to"]) == ("cc2", "inverter")
    assert flows["inverter-loads"]["watts"] == 245
    assert flows["inverter-battery"]["watts"] == round(22.1 * 53.4)  # positive = charging
    assert flows["inverter-battery"]["approx"] is False
    assert flows["generator-inverter"]["active"] is False


def test_view_battery(settings):
    b = build_view(live_state(settings, LIVE), T0)["battery"]
    assert b["soc_pct"] == 47 and b["current_a"] == 22.1 and b["state"] == "charging"
    assert b["remaining_ah"] == 206.8 and b["capacity_ah"] == 440
    assert b["eta"].startswith("≈ ") and b["eta"].endswith("to full")
    assert b["band"] == {"key": "normal", "label": "Normal"}
    assert b["temp_c"] is None  # no real sensor configured
    assert b["today"]["todays_net_input_ah"]["value"] == 39
    assert b["other_shunts"] == []  # B and C are unused


def test_view_generator_off_and_running(settings):
    off = build_view(live_state(settings, LIVE), T0)["generator"]
    assert off["label"] == "Generator" and off["status"] == "Off" and not off["running"]
    on = build_view(live_state(settings, GEN), T0)
    g = on["generator"]
    assert g["running"] and g["status"] == "Running"
    assert g["input_v"] == 241
    assert g["power_w"] == 8 * 240 + 8 * 241
    assert g["charging_a"] == 10
    assert on["inverter"]["mode"] == "Charge"
    gen_flow = next(f for f in on["flows"] if f["id"] == "generator-inverter")
    assert gen_flow["active"] and gen_flow["watts"] == g["power_w"]


def test_view_status_live_and_stale(settings):
    live = live_state(settings, LIVE)
    assert build_view(live, T0 + timedelta(seconds=2))["status"]["stale"] is False
    assert build_view(live, T0 + timedelta(seconds=20))["status"]["stale"] is False  # brief drop: ignored
    st = build_view(live, T0 + timedelta(seconds=31))["status"]
    assert st["stale"] is True and st["age_s"] == 31
    empty = build_view(LiveState(hub=Hub(), settings=settings), T0)
    assert empty["status"]["waiting"] and empty["battery"] == {"present": False}


def test_view_marks_offline_device_and_drops_its_flow(settings):
    live = live_state(settings, LIVE)
    live.hub.check_stale(T0 + timedelta(seconds=31))
    v = build_view(live, T0 + timedelta(seconds=31))
    assert all(not c["online"] for c in v["solar"]["controllers"])
    assert v["solar"]["total_pv_w"] == 0
    assert all(not f["active"] for f in v["flows"] if f["kind"] == "solar")


def test_trends_sample_and_export(settings):
    live = live_state(settings, *[LIVE] * 20)
    assert live.last_sample == {"pv_w:2": 300, "pv_w:3": 1273, "charge_w": 1605, "soc": 47,
                                "battery_w": round(22.1 * 53.4), "load_w": 245}
    exported = live.trends.export(step_s=5)
    assert len(exported["soc"]) == 4  # 20 one-second samples thinned to 5 s steps
    old = live_state(settings, LIVE, start=T0 - timedelta(minutes=20))
    old.trends.sample(decode_packet(LIVE, T0), settings)
    assert len(old.trends.series["soc"]) == 1  # older than 15 minutes is dropped


def test_voltage_band_and_hours():
    assert voltage_band(47.9, "LiFePO4") == ("critical", "Critical low")
    assert voltage_band(50.0, "LiFePO4")[0] == "low"
    assert voltage_band(53.4, "LiFePO4")[0] == "normal"
    assert voltage_band(56.0, "lifepo4")[0] == "charging"
    assert voltage_band(57.0, "LiFePO4")[0] == "over"
    assert voltage_band(53.4, None) is None and voltage_band(53.4, "AGM") is None
    assert format_hours(1.999) == "2 h 00 min"  # was "1 h 60 min"
    assert format_hours(0.999) == "1 h 00 min"


# ------------------------------------------------------------------------- API
def test_page_static_and_snapshot(settings):
    client = TestClient(create_app(live_state(settings, LIVE)))
    page = client.get("/")
    assert page.status_code == 200 and "SolarMon" in page.text and "/static/app.js" in page.text
    assert client.get("/static/app.js").status_code == 200
    css = client.get("/static/app.css")
    assert css.status_code == 200 and "no-cache" in css.headers["cache-control"]
    snap = client.get("/api/live").json()
    assert snap["solar"]["controllers"][0]["name"] == "Shop Panels"
    assert "soc" in snap["trends"]


def test_snapshot_is_gzipped_when_asked(settings):
    client = TestClient(create_app(live_state(settings, LIVE)))
    r = client.get("/api/live", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and r.json()["battery"]["soc_pct"] == 47


def test_websocket_sends_full_view_then_updates(settings):
    client = TestClient(create_app(live_state(settings, LIVE), tick_s=0.01))
    with client.websocket_connect("/ws/live") as ws:
        first = ws.receive_json()
        assert "trends" in first and first["battery"]["soc_pct"] == 47
        update = ws.receive_json()
        assert "trends" not in update and update["sample"]["values"]["soc"] == 47


# Real packet from 2026-11-29: generator auto-started via the Radian relay (misc 108 = AC2 + relay), charging
AUTO = (
    "[0090EA-E0FC3F]<01,6,00,21,22,00,000,122,122,00,21,22,00,000,124,124,03,000,02,548,108,000>"
    "<04,4,0990,0000,0001,02,00005,550,080,000,00,08>"
)
# Relay on, no AC yet (generator cranking / warming up)
STARTING = "[0090EA-E0FC3F]<01,6,00,00,00,00,000,000,122,00,00,00,00,000,000,123,02,000,00,528,108,000>"


def test_generator_auto_start(settings):
    assert settings.generator_auto_start_relay is True
    g = build_view(live_state(settings, AUTO), T0)["generator"]
    assert g["running"] and g["start"] == "auto" and g["start_requested"]
    s = build_view(live_state(settings, STARTING), T0)["generator"]
    assert s["status"] == "Starting" and s["start_requested"] and not s["running"]
    manual = build_view(live_state(settings, GEN), T0)["generator"]  # misc 076: relay off
    assert manual["running"] and manual["start"] == "manual"
    off = build_view(live_state(settings, LIVE), T0)["generator"]
    assert off["start"] is None and off["status"] == "Off"
    settings.generator_auto_start_relay = False
    assert build_view(live_state(settings, AUTO), T0)["generator"]["start"] is None


def test_generator_start_events():
    hub = Hub(generator_relay=True)
    hub.ingest(decode_packet(LIVE, T0))
    ev = hub.ingest(decode_packet(STARTING, T0 + timedelta(seconds=1)))
    # LIVE's battery monitor (53.4 V, 47%) was the last battery reading before the start
    assert [(e.kind, e.description.split(": ")[1]) for e in ev] == [
        ("generator_start", "generator auto start requested (battery 53.4 V, 47%)")
    ]
    ev = hub.ingest(decode_packet(LIVE, T0 + timedelta(seconds=2)))
    assert [e.kind for e in ev] == ["generator_stop"]


def test_inverter_input_breakdown(settings):
    # LIVE: solar charging 299 + 1306 W, battery charging (not a source), generator off
    inp = build_view(live_state(settings, LIVE), T0)["inverter"]["input"]
    assert inp == {"total_w": 1605, "solar_w": 1605, "generator_w": 0, "battery_w": 0,
                   "peak_today_w": None, "peak_today_at": None}
    # GEN: no controllers in the packet, generator running, battery charging
    g = build_view(live_state(settings, GEN), T0)
    assert g["inverter"]["input"]["generator_w"] == g["generator"]["power_w"]
    assert g["inverter"]["input"]["total_w"] == g["generator"]["power_w"]
    # Discharging battery (negative shunt current) counts as input
    night = "[0090EA-E0FC3F]<01,6,10,00,00,00,000,000,122,10,00,00,00,000,000,123,02,000,00,528,076,000><04,4,0200,0002,0002,08,00039,520,047,000,08,08>"
    inp = build_view(live_state(settings, night), T0)["inverter"]["input"]
    assert inp["battery_w"] == round(20.0 * 52.0) and inp["total_w"] == inp["battery_w"]


def test_inverter_legs_show_input_side(settings):
    legs = build_view(live_state(settings, GEN), T0)["inverter"]["legs"]
    assert [(l["input_v"], l["buy_current_a"], l["charger_current_a"]) for l in legs] == [(240, 8, 5), (241, 8, 5)]
    assert [l["input_v"] for l in build_view(live_state(settings, LIVE), T0)["inverter"]["legs"]] == [0, 0]


def test_generator_start_without_battery_monitor_uses_inverter_voltage():
    hub = Hub(generator_relay=True)
    hub.ingest(decode_packet(LIVE.split("<02")[0], T0))  # inverter only
    ev = hub.ingest(decode_packet(STARTING, T0 + timedelta(seconds=1)))
    assert ev[0].description.endswith("generator auto start requested (battery 52.8 V)")


def test_controllers_report_todays_peak(settings):
    """Each controller card gets today's highest PV output and when it happened."""
    brighter = LIVE.replace(",24,19,067,", ",24,25,067,")  # Post Panels: 25 A × 67 V
    live = live_state(settings, LIVE, brighter, LIVE)
    v = build_view(live, T0 + timedelta(seconds=3))
    peaks = {c["name"]: (c["pv_power_w"], c["peak_today_w"], c["peak_today_at"]) for c in v["solar"]["controllers"]}
    assert peaks["Post Panels"] == (1273, 1675, (T0 + timedelta(seconds=1)).isoformat())
    assert peaks["Shop Panels"] == (300, 300, T0.isoformat())
    # The next local day starts over
    assert build_view(live, T0 + timedelta(days=1))["solar"]["controllers"][0]["peak_today_w"] is None


def test_peak_ignores_late_packets_from_yesterday():
    t = Trends()
    t.note_peak(3, T0 + timedelta(days=1), 500)
    t.note_peak(3, T0, 2000)
    assert t.peak_today(3, T0 + timedelta(days=1))[0] == 500


def test_inverter_reports_todays_peak_input(settings):
    from solarmon.web.view import note_peaks, total_input_w
    brighter = LIVE.replace(",24,19,067,", ",34,25,067,")  # Post Panels charging harder
    live = LiveState(hub=Hub(names=settings.device_names), settings=settings, trends=Trends())
    totals = []
    for i, p in enumerate((LIVE, brighter, LIVE)):
        pkt = decode_packet(p, T0 + timedelta(seconds=i), "192.168.68.101")
        live.hub.ingest(pkt)
        live.trends.sample(pkt, settings)
        totals.append(total_input_w(live, pkt.received_at))
        note_peaks(live, pkt.received_at)  # as Pipeline.handle does
    inp = build_view(live, T0 + timedelta(seconds=3))["inverter"]["input"]
    assert totals[1] > totals[0] == totals[2]
    assert inp["total_w"] == totals[2]
    assert (inp["peak_today_w"], inp["peak_today_at"]) == (totals[1], (T0 + timedelta(seconds=1)).isoformat())


def test_generator_reports_todays_peak_only_when_it_ran(settings):
    from solarmon.web.view import note_peaks
    live = LiveState(hub=Hub(names=settings.device_names), settings=settings, trends=Trends())

    def feed(payload, t):
        pkt = decode_packet(payload, t, "192.168.68.101")
        live.hub.ingest(pkt)
        live.trends.sample(pkt, settings)
        note_peaks(live, t)

    feed(LIVE, T0)
    assert build_view(live, T0)["generator"]["peak_today_w"] is None  # hasn't run today
    feed(GEN, T0 + timedelta(seconds=1))
    feed(GEN.replace(",08,00,000,240,", ",12,00,000,240,", 1), T0 + timedelta(seconds=2))  # L1 buying 12 A
    feed(LIVE, T0 + timedelta(seconds=3))
    g = build_view(live, T0 + timedelta(seconds=4))["generator"]
    assert g["power_w"] == 0
    assert g["peak_today_w"] == 12 * 240 + 8 * 241
    assert g["peak_today_at"] == (T0 + timedelta(seconds=2)).isoformat()


def test_loads_report_todays_peak(settings):
    busier = LIVE.replace("<01,6,01,", "<01,6,09,", 1)  # L1 inverting 9 A
    live = live_state(settings, LIVE, busier, LIVE)
    loads = build_view(live, T0 + timedelta(seconds=3))["loads"]
    assert loads["power_w"] == 245 and loads["peak_today_w"] == 9 * 122 + 123
    assert loads["avg_today_w"] == round((245 + 9 * 122 + 123 + 245) / 3)
    assert loads["kwh_today"] == round((245 + 9 * 122 + 123 + 245) / 3.6e6, 2)
    assert loads["peak_today_at"] == (T0 + timedelta(seconds=1)).isoformat()


def test_load_energy_resets_at_midnight_and_counts_seeded_samples():
    t = Trends()
    t.note_load(T0, 3_600_000.0, samples=3600)  # an hour at 1 kW, as seeded from the database
    t.note_load(T0 + timedelta(seconds=1), 1000)
    assert t.load_today(T0 + timedelta(seconds=2)) == (1.0, 1000)
    assert t.load_today(T0 + timedelta(days=1)) is None
    t.note_load(T0 + timedelta(days=1), 500)
    t.note_load(T0, 9000)  # late packet from the day before: ignored
    assert t.load_today(T0 + timedelta(days=1)) == (0.0, 500)


def test_battery_reports_todays_peak_charge_and_discharge(settings):
    discharging = LIVE.replace(",000,00,08>", ",000,08,08>")  # shunt A negative
    harder = LIVE.replace("<04,4,0221,", "<04,4,0300,")  # charging at 30.0 A
    live = live_state(settings, discharging, LIVE)
    b = build_view(live, T0 + timedelta(seconds=2))["battery"]
    assert b["peak_in_today_w"] == round(22.1 * 53.4) and b["peak_out_today_w"] == round(22.1 * 53.4)
    assert b["peak_out_today_at"] == T0.isoformat()
    assert b["peak_in_today_at"] == (T0 + timedelta(seconds=1)).isoformat()
    live = live_state(settings, LIVE, harder, LIVE)
    b = build_view(live, T0 + timedelta(seconds=3))["battery"]
    assert b["peak_in_today_w"] == round(30.0 * 53.4) and b["peak_out_today_w"] is None
