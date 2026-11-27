from datetime import datetime, timezone

import pytest

from solarmon.decoder import (
    DecodeError,
    decode_charge_controller,
    decode_flexnet_dc,
    decode_fx,
    decode_radian,
    digit_checksum,
)
from solarmon.decoder.flexnet_dc import decode_extra

T = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)


def f(s: str) -> list[str]:
    return s.split(",")


# ------------------------------------------------------------ checksums (app note)
@pytest.mark.parametrize(
    "record",
    [
        "00,2,00,00,00,119,000,00,00,000,01,254,008,000,033",
        "01,2,00,00,00,120,000,00,02,000,01,254,008,000,028",
        "00,6,00,00,00,00,119,000,119,00,00,00,00,121,000,121,04,000,02,554,000,000,056",
        "00,3,00,08,06,034,031,00,05,000,02,262,000,000,045",
        "00,4,0000,0126,0000,02,00023,287,099,001,00,33,062",
    ],
)
def test_app_note_checksums(record):
    fields = f(record)
    assert digit_checksum(fields[:-1]) == int(fields[-1])


def test_checksum_mismatch_rejected():
    with pytest.raises(DecodeError, match="checksum mismatch"):
        decode_fx(f("00,2,00,00,00,119,000,00,00,000,01,254,008,000,034"), T)


def test_wrong_field_count_rejected():
    with pytest.raises(DecodeError, match="expected 22 fields"):
        decode_radian(f("01,6,01,00"), T)


def test_non_numeric_rejected():
    with pytest.raises(DecodeError, match="not a number"):
        decode_charge_controller(f("02,3,00,05,03,1x0,002,06,03,000,02,534,0005,00"), T)


# ------------------------------------------------------------------- FX inverter
def test_fx_app_note_example():
    r = decode_fx(f("00,2,00,00,00,119,000,00,00,000,01,254,008,000,033"), T)
    assert r.model == "FX inverter"
    assert r.operating_mode == "Inverter Off"
    assert r.ac_mode == "AC Drop"
    assert r.battery_voltage_v == 25.4
    assert r.legs[0].grid_input_v == 119
    assert r.nominal_vac == 120
    assert r.aux_output_on is False


def test_fx_230v_scaling_and_aux():
    # misc = 129: 230 V unit (bit 1) + AUX on (bit 128). Voltages x2, currents /2.
    r = decode_fx(f("00,5,10,00,04,115,116,00,02,000,02,512,129,000"), T)
    assert r.model == "FXR inverter"
    leg = r.legs[0]
    assert (leg.grid_input_v, leg.output_v) == (230, 232)
    assert (leg.inverter_current_a, leg.buy_current_a) == (5, 2)
    assert r.nominal_vac == 230 and r.aux_output_on


def test_fx_bitfields():
    r = decode_fx(f("00,2,00,00,00,119,000,00,90,132,01,254,000,010"), T)
    assert r.operating_mode == "Inverter Error"
    assert r.errors == ["Over Temp", "Backfeed"]  # 4 + 128
    assert r.warnings == ["AC Input Freq Low", "Input Vac Low"]  # 2 + 8


# ---------------------------------------------------------------- Radian inverter
def test_radian_app_note_example():
    r = decode_radian(f("00,6,00,00,00,00,119,000,119,00,00,00,00,121,000,121,04,000,02,554,000,000,056"), T)
    assert r.operating_mode == "Silent"
    assert r.ac_mode == "AC Use"
    assert r.active_ac_input == "Grid (AC1)"
    assert r.battery_voltage_v == 55.4
    assert [l.grid_input_v for l in r.legs] == [119, 121]
    assert [l.output_v for l in r.legs] == [119, 121]


def test_radian_live_record():
    r = decode_radian(f("01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000"), T)
    assert r.port == 1
    assert r.operating_mode == "Inverter On"
    assert r.ac_mode == "No AC"
    assert r.active_ac_input == "Generator (AC2)"  # misc 76 = 64 + 8 + 4
    assert r.nominal_vac == 120 and not r.aux_output_on and not r.relay_output_on
    assert r.battery_voltage_v == 52.8
    assert [(l.name, l.output_v, l.inverter_current_a) for l in r.legs] == [("L1", 122, 1), ("L2", 123, 1)]
    assert r.total_load_power_w == 245


def test_radian_230v_doubles_inputs_and_offset_mode():
    r = decode_radian(f("00,6,00,00,00,00,115,000,230,00,00,00,00,116,000,231,14,000,02,512,240,000"), T)
    # misc 240 = 128 (230 V) + 64 (AC2) + 32 (relay) + 16 (AUX)
    assert r.legs[0].grid_input_v == 230 and r.legs[1].grid_input_v == 232
    assert r.legs[0].output_v == 230  # output is not doubled
    assert r.operating_mode == "Offset"
    assert r.aux_output_on and r.relay_output_on and r.active_ac_input == "Generator (AC2)"


def test_radian_load_estimate_with_buy_and_charge():
    # L1: inverting 4, buying 6, charging 0 -> load 10 A
    r = decode_radian(f("00,6,04,00,06,00,120,000,120,00,03,05,00,120,000,120,08,000,02,512,000,000"), T)
    assert r.operating_mode == "Support"
    assert r.legs[0].load_current_a == 10 and r.legs[0].load_power_w == 1200
    assert r.legs[1].load_current_a == 2  # buy 5 - charge 3


# -------------------------------------------------------------- charge controllers
def test_cc_app_note_example():
    r = decode_charge_controller(f("00,3,00,08,06,034,031,00,05,000,02,262,000,000,045"), T)
    assert r.charge_current_a == 8.0
    assert (r.pv_current_a, r.pv_voltage_v, r.pv_power_w) == (6, 34, 204)
    assert r.daily_energy_kwh == 3.1
    assert r.aux_mode == "PV Trigger" and not r.aux_active
    assert r.charger_mode == "Bulk"
    assert r.battery_voltage_v == 26.2


@pytest.mark.parametrize(
    "record, port, pv_w, charge_a, kwh, ah",
    [
        ("02,3,00,05,03,100,002,06,03,000,02,534,0005,00", 2, 300, 5.6, 0.2, 5),  # new controller
        ("03,3,00,24,19,067,011,05,03,000,02,533,0022,00", 3, 1273, 24.5, 1.1, 22),
    ],
)
def test_cc_live_records(record, port, pv_w, charge_a, kwh, ah):
    r = decode_charge_controller(f(record), T)
    assert r.port == port
    assert r.pv_power_w == pv_w
    assert r.charge_current_a == charge_a
    assert r.daily_energy_kwh == kwh
    assert r.daily_amp_hours == ah
    assert r.aux_mode == "Manual" and not r.aux_active
    assert r.charger_mode == "Bulk"


def test_cc_aux_active_faults_and_mx60_ah():
    r = decode_charge_controller(f("00,3,00,10,09,140,050,03,68,224,03,540,9999,00"), T)
    assert r.aux_mode == "Vent Fan" and r.aux_active  # 68 = 64 + 4
    assert r.errors == ["Shorted Battery Sensor", "Too Hot", "High VOC"]  # 224
    assert r.charger_mode == "Absorb"
    assert r.daily_amp_hours is None


# ------------------------------------------------------------------- FLEXnet DC
def test_fndc_app_note_example():
    r = decode_flexnet_dc(f("00,4,0000,0126,0000,02,00023,287,099,001,00,33,062"), T)
    assert [s.current_a for s in r.shunts] == [0.0, 12.6, 0.0]
    assert [s.enabled for s in r.shunts] == [True, True, False]
    assert r.extra.metric == "shunt_b_accumulated_ah" and r.extra.value == 23
    assert r.battery_voltage_v == 28.7
    assert r.state_of_charge_pct == 99
    assert r.battery_temp_c == 23


def test_fndc_live_record_negative_shunt():
    r = decode_flexnet_dc(f("04,4,0026,0001,0000,08,00000,527,065,000,08,08"), T)
    assert [s.current_a for s in r.shunts] == [-2.6, 0.1, 0.0]  # status 8 = shunt A negative
    assert all(s.enabled for s in r.shunts)
    assert r.state_of_charge_pct == 65
    assert r.battery_temp_c == -2
    assert r.extra.metric == "todays_net_input_ah" and r.extra.value == 0


def test_fndc_status_flags_and_no_sensor():
    r = decode_flexnet_dc(f("04,4,0100,0020,0030,07,00085,540,100,010,55,99"), T)
    # status 55 = 1 + 2 + 4 + 16 + 32
    assert r.charge_params_met and r.relay_auto and r.relay_closed
    assert [s.current_a for s in r.shunts] == [10.0, -2.0, -3.0]
    assert [s.enabled for s in r.shunts] == [True, False, True]
    assert r.battery_temp_c is None
    assert r.extra.metric == "todays_min_soc" and r.extra.value == 85


def test_fndc_soc_out_of_range_flagged():
    r = decode_flexnet_dc(f("04,4,0000,0000,0000,08,00000,527,150,000,00,30"), T)
    assert r.state_of_charge_pct is None
    assert r.decode_warnings


@pytest.mark.parametrize(
    "ident, raw, metric, value",
    [
        (8, 100, "todays_net_input_ah", 100),  # app-note example
        (72, 100, "todays_net_input_ah", -100),  # app-note example, negative
        (76, 288, "cf_corrected_net_battery_ah", -288),
        (77, 1494, "cf_corrected_net_battery_kwh", -14.94),
        (11, 370, "todays_net_output_kwh", 3.70),
        (6, 25, "days_since_full", 2.5),
        (64, 281, "shunt_a_accumulated_ah", -281),
    ],
)
def test_fndc_extra_data(ident, raw, metric, value):
    x = decode_extra(ident, raw)
    assert x.metric == metric
    assert x.value == pytest.approx(value)


def test_fndc_reserved_extra_type():
    assert decode_extra(20, 5) is None
