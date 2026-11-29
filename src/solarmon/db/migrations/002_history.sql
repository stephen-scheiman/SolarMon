-- Milestone 4: history that outlives the 30 days of 1-second detail.
--
-- *_1min tables are rolled up from the 1-second tables every minute and kept forever.
-- solar_daily, generator_runs and daily_summary are derived too (by solarmon's rollup
-- job), so they can always be rebuilt from detail while it still exists.

-- ----------------------------------------------------------- 1-minute rollups
CREATE TABLE inverter_1min (
    minute                 timestamptz   NOT NULL,
    port                   smallint      NOT NULL REFERENCES devices (port),
    samples                smallint      NOT NULL,   -- seconds with data in this minute
    operating_mode         text          NOT NULL,   -- most common in the minute
    ac_mode                text          NOT NULL,
    battery_voltage_v      numeric(4,1)  NOT NULL,
    load_power_w           integer       NOT NULL,   -- average
    load_power_max_w       integer       NOT NULL,
    l1_load_power_w        integer,
    l2_load_power_w        integer,
    l1_output_v            smallint,
    l2_output_v            smallint,
    gen_input_v            smallint,                 -- average of the higher leg (GEN, or grid on FX)
    gen_power_w            integer       NOT NULL,   -- average power drawn from the AC input
    charger_current_a      numeric(5,1)  NOT NULL,   -- both legs
    inverter_current_a     numeric(5,1)  NOT NULL,   -- both legs
    relay_on_s             smallint      NOT NULL,   -- seconds the Radian relay was on (AGS)
    PRIMARY KEY (port, minute)
);
CREATE INDEX inverter_1min_minute_idx ON inverter_1min (minute);
COMMENT ON TABLE inverter_1min IS 'Inverter, one row per minute (averages unless the column says max); kept indefinitely';

CREATE TABLE charge_controller_1min (
    minute                 timestamptz   NOT NULL,
    port                   smallint      NOT NULL REFERENCES devices (port),
    samples                smallint      NOT NULL,
    charger_mode           text          NOT NULL,   -- most common in the minute
    pv_voltage_v           smallint      NOT NULL,
    pv_power_w             integer       NOT NULL,
    pv_power_max_w         integer       NOT NULL,
    charge_current_a       numeric(4,1)  NOT NULL,
    charge_power_w         integer       NOT NULL,
    daily_energy_kwh       numeric(4,1)  NOT NULL,   -- the controller's own counter, max in the minute
    PRIMARY KEY (port, minute)
);
CREATE INDEX charge_controller_1min_minute_idx ON charge_controller_1min (minute);
COMMENT ON TABLE charge_controller_1min IS 'Charge controllers, one row per controller per minute; kept indefinitely';

CREATE TABLE battery_monitor_1min (
    minute                 timestamptz   NOT NULL,
    port                   smallint      NOT NULL REFERENCES devices (port),
    samples                smallint      NOT NULL,
    battery_voltage_v      numeric(4,1)  NOT NULL,
    battery_voltage_min_v  numeric(4,1)  NOT NULL,
    battery_voltage_max_v  numeric(4,1)  NOT NULL,
    state_of_charge_pct    smallint,                 -- last in the minute
    battery_current_a      numeric(5,1),             -- signed, + = charging
    battery_power_w        integer,
    PRIMARY KEY (port, minute)
);
CREATE INDEX battery_monitor_1min_minute_idx ON battery_monitor_1min (minute);
COMMENT ON TABLE battery_monitor_1min IS 'Battery monitor, one row per minute; kept indefinitely';

-- -------------------------------------------------------------- daily, solar
CREATE TABLE solar_daily (
    day          date          NOT NULL,
    port         smallint      NOT NULL REFERENCES devices (port),
    energy_kwh   numeric(5,1)  NOT NULL,   -- the controller's daily kWh counter at its peak
    amp_hours    smallint,
    peak_pv_w    integer       NOT NULL,
    PRIMARY KEY (day, port)
);
COMMENT ON TABLE solar_daily IS 'Per charge controller per local day';

-- ------------------------------------------------------------ generator runs
CREATE TABLE generator_runs (
    started_at        timestamptz   PRIMARY KEY,
    stopped_at        timestamptz,              -- NULL while running
    start_kind        text          NOT NULL CHECK (start_kind IN ('auto', 'manual')),
    run_s             integer       NOT NULL,
    energy_kwh        numeric(7,2)  NOT NULL,   -- AC energy drawn from the generator
    start_battery_v   numeric(4,1),
    start_soc_pct     smallint,
    stop_battery_v    numeric(4,1),
    stop_soc_pct      smallint,
    ongoing           boolean       NOT NULL DEFAULT false
);
COMMENT ON TABLE generator_runs IS 'One row per generator run: from first AC on the GEN input (or the AGS relay closing) to AC going away';

-- ------------------------------------------------------------- daily summary
CREATE TABLE daily_summary (
    day                 date          PRIMARY KEY,
    complete            boolean       NOT NULL DEFAULT false,  -- false for today (still changing)
    solar_kwh           numeric(6,2),
    solar_peak_w        integer,
    battery_in_kwh      numeric(6,2),
    battery_out_kwh     numeric(6,2),
    load_kwh            numeric(6,2),
    load_peak_w         integer,
    soc_min_pct         smallint,
    soc_max_pct         smallint,
    battery_min_v       numeric(4,1),
    battery_max_v       numeric(4,1),
    generator_run_s     integer       NOT NULL DEFAULT 0,
    generator_kwh       numeric(6,2)  NOT NULL DEFAULT 0,
    generator_starts    smallint      NOT NULL DEFAULT 0,
    data_seconds        integer       NOT NULL DEFAULT 0,      -- seconds with at least one data packet
    day_seconds         integer       NOT NULL DEFAULT 0,      -- seconds in the day so far
    coverage_pct        numeric(5,2),
    pauses              integer       NOT NULL DEFAULT 0,      -- gaps of more than 10 s in the stream
    pause_s             integer       NOT NULL DEFAULT 0,
    updated_at          timestamptz   NOT NULL DEFAULT now()
);
COMMENT ON TABLE daily_summary IS 'One row per local day: energy, battery range, generator use and how much of the day was captured';

-- -------------------------------------------------------------------- views
DROP VIEW v_solar_daily;
CREATE VIEW v_solar_daily AS
SELECT s.day, coalesce(d.name, d.model) AS name, s.port, s.energy_kwh, s.amp_hours, s.peak_pv_w
FROM solar_daily s JOIN devices d USING (port)
ORDER BY s.day DESC, s.port;
COMMENT ON VIEW v_solar_daily IS 'Per controller per local day (kept indefinitely). Controllers reset their kWh at wake-up, so this is the day''s peak counter value';

CREATE VIEW v_daily AS
SELECT day, solar_kwh, battery_in_kwh, battery_out_kwh, load_kwh,
       soc_min_pct, soc_max_pct,
       round(generator_run_s / 3600.0, 2) AS generator_hours, generator_kwh, generator_starts,
       coverage_pct, pauses, complete
FROM daily_summary
ORDER BY day DESC;

CREATE VIEW v_generator_runs AS
SELECT started_at, stopped_at, start_kind,
       make_interval(secs => run_s) AS run_time, energy_kwh,
       start_battery_v, start_soc_pct, stop_battery_v, stop_soc_pct, ongoing
FROM generator_runs
ORDER BY started_at DESC;
