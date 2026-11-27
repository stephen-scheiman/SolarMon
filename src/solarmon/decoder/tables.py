"""Code-to-label tables from the OutBack "MATE3-Class System Display Data Logging
References" application note (RF-GE-7/21/17). Table numbers refer to that note."""

DEVICE_MODELS = {
    2: "FX inverter",
    3: "Charge controller",
    4: "FLEXnet DC battery monitor",
    5: "FXR inverter",
    6: "Radian inverter",
}

# Table 2 (FX) / Table 8 (Radian). Codes 11, 12 and 14 are Radian-only.
FX_OPERATING_MODES = {
    0: "Inverter Off",
    1: "Search",
    2: "Inverter On",
    3: "Charge",
    4: "Silent",
    5: "Float",
    6: "Equalize",
    7: "Charger Off",
    8: "Support",
    9: "Sell Enabled",
    10: "Pass-through",
    90: "Inverter Error",
    91: "AGS Error",
    92: "Comm Error",
}
RADIAN_OPERATING_MODES = {
    **FX_OPERATING_MODES,
    11: "Slave Inverter On",
    12: "Slave Inverter Off",
    14: "Offset",
}

# Table 4 (FX) / Table 10 (Radian)
AC_MODES = {0: "No AC", 1: "AC Drop", 2: "AC Use"}

# Table 3 (FX) / Table 9 (Radian) - bitfields
FX_ERRORS = {
    1: "Low Vac Output",
    2: "Stacking Error",
    4: "Over Temp",
    8: "Low Battery",
    16: "Phase Loss",
    32: "High Battery",
    64: "Shorted Output",
    128: "Backfeed",
}
RADIAN_ERRORS = {**FX_ERRORS, 16: "Comm Fault"}

# Table 6 (FX) / Table 12 (Radian) - bitfields
FX_WARNINGS = {
    1: "AC Input Freq High",
    2: "AC Input Freq Low",
    4: "Input Vac High",
    8: "Input Vac Low",
    16: "Buy Amps > Input Size",
    32: "Temp Sensor Failed",
    64: "Comm Error",  # "Shorted Relay Fault" on FX3048T firmware 67
    128: "Fan Failure",
}
RADIAN_WARNINGS = {**FX_WARNINGS, 64: "Phase Loss"}

# Table 5 (FX Misc) and Table 11 (Radian Misc) bits
FX_MISC_230V = 1
FX_MISC_AUX_ON = 128
RADIAN_MISC_AUX_ON = 16
RADIAN_MISC_RELAY_ON = 32
RADIAN_MISC_AC2_SELECTED = 64
RADIAN_MISC_230V = 128

# Table 14 - charge controller AUX modes (add 64 when the output is active)
CC_AUX_MODES = {
    0: "Disabled",
    1: "Diversion",
    2: "Remote",
    3: "Manual",
    4: "Vent Fan",
    5: "PV Trigger",
    6: "Float",
    7: "Fault Output",
    8: "Night Light",
    9: "PWM Diversion",
    10: "Low Battery",
}
CC_AUX_ACTIVE_OFFSET = 64

# Table 15 - charge controller fault bits. 8 and 16 are used by FLEXmax 100 / Extreme.
CC_ERRORS = {
    8: "Fault Input Active",
    16: "Over Temperature",
    32: "Shorted Battery Sensor",
    64: "Too Hot",
    128: "High VOC",
}

# Table 16
CC_CHARGER_MODES = {0: "Silent", 1: "Float", 2: "Bulk", 3: "Absorb", 4: "Equalize"}

# Table 18 - FLEXnet DC extra data: type -> (metric key, label, unit, divisor)
FNDC_EXTRA_NEGATIVE_FLAG = 64
FNDC_EXTRA_DATA = {
    0: ("shunt_a_accumulated_ah", "Accumulated Ah, shunt A", "Ah", 1),
    1: ("shunt_a_accumulated_kwh", "Accumulated kWh, shunt A", "kWh", 100),
    2: ("shunt_b_accumulated_ah", "Accumulated Ah, shunt B", "Ah", 1),
    3: ("shunt_b_accumulated_kwh", "Accumulated kWh, shunt B", "kWh", 100),
    4: ("shunt_c_accumulated_ah", "Accumulated Ah, shunt C", "Ah", 1),
    5: ("shunt_c_accumulated_kwh", "Accumulated kWh, shunt C", "kWh", 100),
    6: ("days_since_full", "Days since full charge", "days", 10),
    7: ("todays_min_soc", "Today's minimum SOC", "%", 1),
    8: ("todays_net_input_ah", "Today's net input Ah", "Ah", 1),
    9: ("todays_net_output_ah", "Today's net output Ah", "Ah", 1),
    10: ("todays_net_input_kwh", "Today's net input kWh", "kWh", 100),
    11: ("todays_net_output_kwh", "Today's net output kWh", "kWh", 100),
    12: ("cf_corrected_net_battery_ah", "Charge-factor-corrected net battery Ah", "Ah", 1),
    13: ("cf_corrected_net_battery_kwh", "Charge-factor-corrected net battery kWh", "kWh", 100),
}

# Table 19 - FLEXnet DC status flags
FNDC_STATUS_CHARGE_PARAMS_MET = 1
FNDC_STATUS_RELAY_AUTO = 2  # 0 = manual, 1 = automatic
FNDC_STATUS_RELAY_CLOSED = 4  # 0 = open, 1 = closed
FNDC_STATUS_SHUNT_NEGATIVE = {"A": 8, "B": 16, "C": 32}
FNDC_TEMP_NO_SENSOR = 99
FNDC_TEMP_OFFSET = 10


def label(table: dict[int, str], code: int) -> str:
    return table.get(code, f"Unknown ({code})")


def bit_labels(value: int, table: dict[int, str]) -> list[str]:
    """Expand an additive bitfield into its labels, lowest bit first."""
    out = []
    for i in range(value.bit_length()):
        bit = 1 << i
        if value & bit:
            out.append(table.get(bit, f"Unknown bit {bit}"))
    return out
