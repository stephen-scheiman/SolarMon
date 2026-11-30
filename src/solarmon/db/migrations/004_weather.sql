-- Milestone 7, step 1: modeled sunlight and weather for the site, from Open-Meteo.
-- One row per 15 minutes; values are averages over the interval that starts at ts.
-- Small (about 35,000 rows a year), so not partitioned and kept indefinitely.

CREATE TABLE weather_model (
    ts           timestamptz   PRIMARY KEY,           -- start of the 15-minute interval
    ghi_wm2      smallint      NOT NULL,              -- sunlight on a level surface (global horizontal)
    dni_wm2      smallint,                            -- direct beam, on a surface facing the sun
    dhi_wm2      smallint,                            -- diffuse (sky) light on a level surface
    air_temp_c   numeric(4,1),                        -- 2 m air temperature
    cloud_pct    smallint,                            -- cloud cover at the nearest hour
    fetched_at   timestamptz   NOT NULL DEFAULT now() -- the model revises recent values; newest fetch wins
);
COMMENT ON TABLE weather_model IS 'Open-Meteo modeled sunlight and weather for the site, 15-minute intervals; kept indefinitely';

-- Per local day: sunlight in kWh/m² (= "peak sun hours"), cloud and temperature.
CREATE VIEW weather_daily AS
SELECT ts::date                       AS day,
       sum(ghi_wm2) / 4000.0          AS sun_kwh_m2,
       count(*)                       AS intervals,     -- 96 for a whole day
       round(avg(cloud_pct)
             FILTER (WHERE ghi_wm2 > 0))::smallint AS daylight_cloud_pct,
       min(air_temp_c)                AS air_temp_min_c,
       max(air_temp_c)                AS air_temp_max_c
FROM weather_model
GROUP BY 1;
COMMENT ON VIEW weather_daily IS 'Modeled sunlight (kWh/m², i.e. peak sun hours), daylight cloud cover and air temperature range per local day';
