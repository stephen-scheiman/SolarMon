-- SolarMon initial schema.
--
-- Conventions (see docs/DESIGN.md §5.1):
--   * column names carry their unit: battery_voltage_v, pv_power_w, daily_energy_kwh
--   * states are stored as text labels, with the raw code alongside in *_code
--   * bitfields are stored as text arrays of labels ('{Over Temp,Backfeed}'), plus the raw code
--   * all times are timestamptz; psql shows them in this Mac's time zone
--   * high-volume tables are partitioned by local day (created by solarmon_ensure_partitions)

-- ---------------------------------------------------------------- reference
CREATE TABLE code_labels (
    category    text     NOT NULL,   -- e.g. 'radian_operating_mode', 'cc_charger_mode'
    code        integer  NOT NULL,
    label       text     NOT NULL,
    PRIMARY KEY (category, code)
);
COMMENT ON TABLE code_labels IS 'OutBack code-to-label tables (from the MATE3 data-logging app note); refreshed by solarmon on every migrate';

CREATE TABLE devices (
    port          smallint     PRIMARY KEY,
    device_type   smallint     NOT NULL,
    model         text         NOT NULL,
    name          text,                    -- from config.toml [devices]
    first_seen    timestamptz  NOT NULL,
    last_seen     timestamptz  NOT NULL
);
COMMENT ON TABLE devices IS 'OutBack devices seen on the MATE3s HUB, by port';

-- ------------------------------------------------------------- raw datagrams
CREATE TABLE raw_packets (
    received_at   timestamptz  NOT NULL,
    source_ip     inet,
    kind          text         NOT NULL,   -- 'data' | 'mate_log' | 'unknown'
    status        text         NOT NULL,   -- 'decoded' | 'partial' | 'error' | 'ignored'
    payload       text         NOT NULL,
    errors        text[]       NOT NULL DEFAULT '{}',
    PRIMARY KEY (received_at)              -- microsecond receive time; also de-duplicates spool replays
) PARTITION BY RANGE (received_at);
COMMENT ON TABLE raw_packets IS 'Every datagram exactly as received, for audit and re-decoding';

-- ------------------------------------------------------------------ readings
CREATE TABLE inverter_readings (
    ts                       timestamptz   NOT NULL,
    port                     smallint      NOT NULL REFERENCES devices (port),
    model                    text          NOT NULL,
    operating_mode           text          NOT NULL,
    operating_mode_code      smallint      NOT NULL,
    ac_mode                  text          NOT NULL,
    ac_mode_code             smallint      NOT NULL,
    active_ac_input          text,                     -- Radian: 'Grid (AC1)' | 'Generator (AC2)'
    battery_voltage_v        numeric(4,1)  NOT NULL,
    total_output_power_w     integer       NOT NULL,   -- derived: sum of legs
    total_load_power_w       integer       NOT NULL,   -- derived: sum of legs
    l1_output_v              smallint,
    l1_inverter_current_a    numeric(4,1),
    l1_charger_current_a     numeric(4,1),
    l1_buy_current_a         numeric(4,1),
    l1_sell_current_a        numeric(4,1),
    l1_grid_input_v          smallint,
    l1_gen_input_v           smallint,
    l1_output_power_w        integer,                  -- derived: output V x inverter A
    l1_load_current_a        numeric(4,1),             -- derived: inverter + buy - charger
    l1_load_power_w          integer,                  -- derived
    l2_output_v              smallint,
    l2_inverter_current_a    numeric(4,1),
    l2_charger_current_a     numeric(4,1),
    l2_buy_current_a         numeric(4,1),
    l2_sell_current_a        numeric(4,1),
    l2_grid_input_v          smallint,
    l2_gen_input_v           smallint,
    l2_output_power_w        integer,
    l2_load_current_a        numeric(4,1),
    l2_load_power_w          integer,
    errors                   text[]        NOT NULL,
    error_code               smallint      NOT NULL,
    warnings                 text[]        NOT NULL,
    warning_code             smallint      NOT NULL,
    aux_output_on            boolean       NOT NULL,
    relay_output_on          boolean,
    nominal_vac              smallint      NOT NULL,
    misc_code                smallint      NOT NULL,
    PRIMARY KEY (port, ts)
) PARTITION BY RANGE (ts);
COMMENT ON TABLE inverter_readings IS 'Radian / FX inverter, one row per second; L2 columns are NULL for single-phase FX';

CREATE TABLE charge_controller_readings (
    ts                   timestamptz   NOT NULL,
    port                 smallint      NOT NULL REFERENCES devices (port),
    pv_voltage_v         smallint      NOT NULL,
    pv_current_a         smallint      NOT NULL,
    pv_power_w           integer       NOT NULL,   -- derived: PV V x PV A
    charge_current_a     numeric(4,1)  NOT NULL,
    charge_power_w       integer       NOT NULL,   -- derived: battery V x charge A
    battery_voltage_v    numeric(4,1)  NOT NULL,
    charger_mode         text          NOT NULL,
    charger_mode_code    smallint      NOT NULL,
    aux_mode             text          NOT NULL,
    aux_mode_code        smallint      NOT NULL,
    aux_active           boolean       NOT NULL,
    errors               text[]        NOT NULL,
    error_code           smallint      NOT NULL,
    daily_energy_kwh     numeric(4,1)  NOT NULL,
    daily_amp_hours      smallint,                 -- NULL when the controller doesn't report it
    PRIMARY KEY (port, ts)
) PARTITION BY RANGE (ts);
COMMENT ON TABLE charge_controller_readings IS 'FLEXmax charge controllers, one row per controller per second';

CREATE TABLE battery_monitor_readings (
    ts                     timestamptz   NOT NULL,
    port                   smallint      NOT NULL REFERENCES devices (port),
    battery_voltage_v      numeric(4,1)  NOT NULL,
    state_of_charge_pct    smallint,
    battery_current_a      numeric(5,1),            -- signed, from the configured battery shunt
    battery_power_w        integer,                 -- derived: voltage x battery current
    shunt_a_current_a      numeric(5,1)  NOT NULL,  -- signed
    shunt_b_current_a      numeric(5,1)  NOT NULL,
    shunt_c_current_a      numeric(5,1)  NOT NULL,
    shunt_a_enabled        boolean       NOT NULL,
    shunt_b_enabled        boolean       NOT NULL,
    shunt_c_enabled        boolean       NOT NULL,
    battery_temp_c         smallint,                -- NULL when no real sensor (config)
    charge_params_met      boolean       NOT NULL,
    relay_auto             boolean       NOT NULL,
    relay_closed           boolean       NOT NULL,
    status_code            smallint      NOT NULL,
    extra_metric           text,                    -- the slow value carried by this packet
    extra_value            numeric(10,2),
    extra_unit             text,
    PRIMARY KEY (port, ts)
) PARTITION BY RANGE (ts);
COMMENT ON TABLE battery_monitor_readings IS 'FLEXnet DC battery monitor, one row per second';

-- FLEXnet DC slow values ("extra data"), latest value per local day
CREATE TABLE battery_monitor_daily (
    day          date           NOT NULL,
    port         smallint       NOT NULL REFERENCES devices (port),
    metric       text           NOT NULL,   -- 'todays_net_input_ah', 'days_since_full', ...
    label        text           NOT NULL,   -- 'Today''s net input Ah'
    value        numeric(10,2)  NOT NULL,
    unit         text           NOT NULL,   -- 'Ah' | 'kWh' | 'days' | '%'
    updated_at   timestamptz    NOT NULL,
    PRIMARY KEY (day, port, metric)
);
COMMENT ON TABLE battery_monitor_daily IS 'FLEXnet DC slowly-changing values; one row per day, port and metric, holding the latest value';

-- ------------------------------------------------------------------- events
CREATE TABLE events (
    id            bigserial    PRIMARY KEY,
    ts            timestamptz  NOT NULL,
    port          smallint,
    kind          text         NOT NULL,   -- 'mode_change', 'error_set', 'device_offline', ...
    severity      text         NOT NULL CHECK (severity IN ('info', 'warning', 'error')),
    description   text         NOT NULL,   -- 'Post Panels (charge controller, port 03): charger mode Bulk → Absorb'
    UNIQUE NULLS NOT DISTINCT (ts, port, kind, description)
);
CREATE INDEX events_ts_idx ON events (ts);
COMMENT ON TABLE events IS 'State changes: modes, errors and warnings set/cleared, devices offline/online';

-- --------------------------------------------------------------- partitions
-- Creates one partition per local day for each partitioned table, for every day
-- from from_day to to_day inclusive. Safe to call repeatedly.
CREATE FUNCTION solarmon_ensure_partitions(from_day date, to_day date) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    t       text;
    d       date;
    pname   text;
    created integer := 0;
BEGIN
    FOREACH t IN ARRAY ARRAY['raw_packets', 'inverter_readings', 'charge_controller_readings',
                             'battery_monitor_readings'] LOOP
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

-- -------------------------------------------------------------------- views
CREATE VIEW v_devices AS
SELECT port, coalesce(name, model) AS name, model, device_type, first_seen, last_seen,
       date_trunc('second', now() - last_seen) AS since_last_seen
FROM devices
ORDER BY port;

CREATE VIEW v_latest_inverter AS
SELECT DISTINCT ON (r.port) coalesce(d.name, d.model) AS name, r.*
FROM inverter_readings r JOIN devices d USING (port)
WHERE r.ts > now() - interval '1 day'
ORDER BY r.port, r.ts DESC;

CREATE VIEW v_latest_charge_controllers AS
SELECT DISTINCT ON (r.port) coalesce(d.name, d.model) AS name, r.*
FROM charge_controller_readings r JOIN devices d USING (port)
WHERE r.ts > now() - interval '1 day'
ORDER BY r.port, r.ts DESC;

CREATE VIEW v_latest_battery AS
SELECT DISTINCT ON (r.port) r.*
FROM battery_monitor_readings r
WHERE r.ts > now() - interval '1 day'
ORDER BY r.port, r.ts DESC;

CREATE VIEW v_battery_today AS
SELECT label, value, unit, updated_at
FROM battery_monitor_daily
WHERE day = current_date
ORDER BY metric;

CREATE VIEW v_solar_daily AS
SELECT r.ts::date AS day, coalesce(d.name, d.model) AS name, r.port,
       max(r.daily_energy_kwh) AS energy_kwh,
       max(r.daily_amp_hours)  AS amp_hours,
       max(r.pv_power_w)       AS peak_pv_w
FROM charge_controller_readings r JOIN devices d USING (port)
GROUP BY 1, 2, 3
ORDER BY 1 DESC, 3;
COMMENT ON VIEW v_solar_daily IS 'Per controller per local day. Controllers reset their kWh at wake-up, so this is the day''s peak counter value';

CREATE VIEW v_recent_events AS
SELECT ts, severity, description, kind, port
FROM events
WHERE ts > now() - interval '7 days'
ORDER BY ts DESC;
