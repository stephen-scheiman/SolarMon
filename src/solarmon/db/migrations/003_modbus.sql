-- Values read from the MATE3s over Modbus (SunSpec), which the UDP stream doesn't carry:
-- AC input (generator) frequency and voltage, and the Radian's power-module temperatures.

CREATE TABLE inverter_modbus_readings (
    ts                   timestamptz   NOT NULL,
    port                 smallint      NOT NULL,
    ac_input_hz          numeric(4,1),            -- 0 when there is no AC on the input
    ac_input_v           smallint,
    ac_input_state       smallint,                -- raw code from the MATE3s
    ac_input_selection   smallint,                -- raw code from the MATE3s
    min_ac_input_v       smallint,
    max_ac_input_v       smallint,
    temp_comp_target_v   numeric(4,1),            -- temperature-compensated charge target
    l_transformer_c      smallint,                -- left power module
    l_capacitor_c        smallint,
    l_fet_c              smallint,
    r_transformer_c      smallint,                -- right power module
    r_capacitor_c        smallint,
    r_fet_c              smallint,
    PRIMARY KEY (port, ts)
) PARTITION BY RANGE (ts);
COMMENT ON TABLE inverter_modbus_readings IS 'Radian values polled over Modbus every few seconds (SunSpec model 64115)';

CREATE TABLE inverter_modbus_1min (
    minute               timestamptz   NOT NULL,
    port                 smallint      NOT NULL,
    samples              smallint      NOT NULL,
    ac_input_hz          numeric(4,1),            -- average while AC was present
    ac_input_v           smallint,                -- average while AC was present
    l_transformer_max_c  smallint,
    l_capacitor_max_c    smallint,
    l_fet_max_c          smallint,
    r_transformer_max_c  smallint,
    r_capacitor_max_c    smallint,
    r_fet_max_c          smallint,
    PRIMARY KEY (port, minute)
);
CREATE INDEX inverter_modbus_1min_minute_idx ON inverter_modbus_1min (minute);
COMMENT ON TABLE inverter_modbus_1min IS 'Modbus values per minute: generator frequency/voltage while running, hottest module temperatures; kept indefinitely';

CREATE OR REPLACE FUNCTION solarmon_ensure_partitions(from_day date, to_day date) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    t       text;
    d       date;
    pname   text;
    created integer := 0;
BEGIN
    FOREACH t IN ARRAY ARRAY['raw_packets', 'inverter_readings', 'charge_controller_readings',
                             'battery_monitor_readings', 'inverter_modbus_readings'] LOOP
        d := from_day;
        WHILE d <= to_day LOOP
            pname := t || '_p' || to_char(d, 'YYYYMMDD');
            IF to_regclass(pname) IS NULL THEN
                EXECUTE format('CREATE TABLE %I PARTITION OF %I FOR VALUES FROM (%L) TO (%L)',
                               pname, t, d::timestamptz, (d + 1)::timestamptz);
                created := created + 1;
            END IF;
            d := d + 1;
        END LOOP;
    END LOOP;
    RETURN created;
END
$$;

SELECT solarmon_ensure_partitions(current_date - 1, current_date + 2);
