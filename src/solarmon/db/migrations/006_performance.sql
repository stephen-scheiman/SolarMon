-- Milestone 7, step 3: daily solar performance without array details (learned baselines).
-- Recomputed by the rollup job; safe to rebuild from the tables they're derived from.

CREATE TABLE solar_conditions_daily (
    day               date          PRIMARY KEY,
    sun_kwh_m2        numeric(5,2),             -- sunlight on a level surface (peak sun hours)
    sun_source        text,                     -- 'station' (measured) or 'model' (Open-Meteo)
    clear_sky_kwh_m2  numeric(5,2),             -- what a cloudless sky would have given (Haurwitz)
    clearness         numeric(4,2),             -- sun ÷ clear sky
    cloud_pct         smallint,                 -- modeled daylight cloud cover
    is_clear          boolean       NOT NULL,   -- clearness >= 0.75 and cloud <= 30%
    complete          boolean       NOT NULL,   -- the day is over and its sunlight data is whole
    updated_at        timestamptz   NOT NULL DEFAULT now()
);
COMMENT ON TABLE solar_conditions_daily IS 'How sunny each day was, measured against a cloudless sky';

CREATE TABLE array_performance_daily (
    day               date          NOT NULL,
    port              smallint      NOT NULL REFERENCES devices (port),
    energy_kwh        numeric(5,1),             -- from the controller's own counter
    curtailed_pct     numeric(4,1),             -- share of daylight spent in Absorb/Float/Equalize (battery full)
    yield_kwh_per_sun numeric(5,2),             -- kWh per kWh/m² of sunlight (per peak sun hour)
    baseline_yield    numeric(5,2),             -- median yield on recent clear, unthrottled days
    baseline_days     smallint      NOT NULL DEFAULT 0,
    expected_kwh      numeric(5,1),             -- baseline_yield × today's sunlight
    performance_pct   numeric(5,1),             -- energy ÷ expected
    peer_ratio        numeric(5,2),             -- this array's kWh ÷ the other arrays' kWh
    peer_baseline     numeric(5,2),             -- median peer_ratio on recent clear, unthrottled days
    eligible          boolean       NOT NULL,   -- clear, complete and unthrottled: used for baselines and judging
    PRIMARY KEY (day, port)
);
COMMENT ON TABLE array_performance_daily IS 'Each array''s daily output judged against its own clear-day history and against the other array';
