import tomllib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solarmon.config import Settings, apply_config
from solarmon.decoder import decode_flexnet_dc, decode_packet
from solarmon.derived import battery_status, format_hours, visible_shunts
from solarmon.display import Style, render_panel, summary_line
from solarmon.hub import Hub

T = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
EXAMPLE = Path(__file__).parent.parent / "config.example.toml"
LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<02,3,00,05,03,100,002,06,03,000,02,534,0005,00><03,3,00,24,19,067,011,05,03,000,02,533,0022,00>"
    "<04,4,0221,0002,0002,06,00017,534,047,000,00,08>"
)


@pytest.fixture
def settings() -> Settings:
    return apply_config(Settings(), tomllib.loads(EXAMPLE.read_text()))


def test_example_config(settings):
    assert settings.device_names == {1: "Radian GS8048A Inverter", 2: "Shop Panels", 3: "Post Panels", 4: "FLEXnet DC"}
    assert settings.shunt_labels == {"A": "Battery", "B": None, "C": None}
    assert settings.battery_shunt == "A"
    assert settings.battery_capacity_ah == 440
    assert settings.full_detail_days == 30
    assert settings.udp_port == 57027
    assert settings.battery_chemistry == "LiFePO4"
    assert settings.has_temperature_sensor is False
    assert settings.has_grid is False


def test_bad_battery_shunt_rejected():
    with pytest.raises(ValueError):
        apply_config(Settings(), {"battery": {"shunt": "D"}})


def test_defaults_without_config():
    s = Settings()
    assert s.battery_shunt is None and s.battery_capacity_ah is None and s.device_names == {}


def test_battery_status_charging(settings):
    bm = decode_flexnet_dc("04,4,0221,0002,0002,06,00017,534,047,000,00,08".split(","), T)
    bs = battery_status(bm, settings)
    assert bs.current_a == 22.1
    assert bs.power_w == round(22.1 * 53.4)
    assert bs.remaining_ah == 206.8  # 47% of 440
    assert bs.hours_to_full == round((440 - 206.8) / 22.1, 1)
    assert bs.hours_to_empty is None


def test_battery_status_discharging(settings):
    bm = decode_flexnet_dc("04,4,0123,0001,0001,10,00005,526,069,000,08,08".split(","), T)  # shunt A negative
    bs = battery_status(bm, settings)
    assert bs.current_a == -12.3
    assert bs.hours_to_empty == round(440 * 0.69 / 12.3, 1)
    assert bs.hours_to_full is None


def test_battery_status_no_estimate_when_idle(settings):
    bm = decode_flexnet_dc("04,4,0003,0001,0001,10,00005,526,069,000,00,08".split(","), T)
    bs = battery_status(bm, settings)
    assert bs.current_a == 0.3 and bs.hours_to_full is None and bs.hours_to_empty is None


def test_battery_status_without_settings():
    bm = decode_flexnet_dc("04,4,0221,0002,0002,06,00017,534,047,000,00,08".split(","), T)
    bs = battery_status(bm, Settings())
    assert bs.current_a is None and bs.remaining_ah is None


def test_unused_shunts_hidden(settings):
    bm = decode_flexnet_dc("04,4,0221,0002,0002,06,00017,534,047,000,00,08".split(","), T)
    assert [(lbl, s.name) for lbl, s in visible_shunts(bm, settings)] == [("Battery", "A")]


@pytest.mark.parametrize("h, text", [(0.5, "30 min"), (10.55, "10 h 33 min"), (72, "3.0 days")])
def test_format_hours(h, text):
    assert format_hours(h) == text


def test_hub_events_use_names(settings):
    hub = Hub(names=settings.device_names)
    ev = hub.ingest(decode_packet(LIVE, T))
    descs = [e.description for e in ev]
    assert "Shop Panels (charge controller, port 02) detected: Charge controller" in descs
    assert "Post Panels (charge controller, port 03) detected: Charge controller" in descs
    assert "Radian GS8048A Inverter (inverter, port 01) detected: Radian inverter" in descs


def test_panel_and_line_use_settings(settings):
    hub = Hub(names=settings.device_names)
    p = decode_packet(LIVE, T)
    hub.ingest(p)
    panel = render_panel(hub, T, Style(False), settings)
    assert "SHOP PANELS  port 02" in panel and "POST PANELS  port 03" in panel
    assert "+22.1 A (+1180 W, charging)" in panel
    assert "207 of 440 Ah" in panel
    assert "to full" in panel
    assert "Shunt B" not in panel and "Shunt C" not in panel
    assert "BATTERY LiFePO4  port 04" in panel
    assert "temp" not in panel  # no real sensor
    assert "Generator: No AC" in panel
    assert "grid in" not in panel and "sell" not in panel
    assert "from generator 0 A   gen in 0 V" in panel
    line = summary_line(p, settings)
    assert "Shop Panels Bulk PV 300W" in line and "BAT04 47% 53.4V +22.1A" in line


def test_panel_defaults_show_grid_and_temperature():
    hub = Hub()
    hub.ingest(decode_packet(LIVE, T))
    panel = render_panel(hub, T, Style(False), Settings())
    assert "AC: No AC · Generator (AC2) selected" in panel
    assert "grid in 0 V  gen in 0 V" in panel
    assert "temp -2 °C" in panel
