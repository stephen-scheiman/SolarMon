-- Milestone 7, step 2: measured weather from the Davis station and outdoor AirLink, via the
-- WeatherLink v2 API. One row per archive record: every 5 minutes for the station ('iss',
-- with the barometer folded in), every 15 minutes for the AirLink ('airlink').
-- Stored in metric like the rest of the database; the dashboard shows °F, mph and inches.

CREATE TABLE weather_station (
    ts            timestamptz   NOT NULL,      -- start of the archive interval
    sensor        text          NOT NULL,      -- 'iss' (station) or 'airlink' (outdoor air quality)
    interval_s    integer       NOT NULL,
    temp_c        numeric(4,1),                -- average over the interval
    temp_lo_c     numeric(4,1),
    temp_hi_c     numeric(4,1),
    hum_pct       numeric(4,1),
    dew_point_c   numeric(4,1),
    wind_avg_ms   numeric(4,1),
    wind_hi_ms    numeric(4,1),
    wind_dir_deg  smallint,                    -- prevailing direction
    rain_mm       numeric(5,1),                -- rain that fell in the interval
    bar_hpa       numeric(5,1),                -- sea-level pressure
    solar_wm2     smallint,                    -- measured sunlight (needs the Davis solar sensor)
    uv_index      numeric(3,1),
    pm2p5_ugm3    numeric(6,1),                -- fine particles (smoke)
    pm10_ugm3     numeric(6,1),
    aqi           smallint,                    -- US EPA AQI, average over the interval
    station_id    integer       NOT NULL,
    fetched_at    timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (sensor, ts)
);
CREATE INDEX weather_station_ts_idx ON weather_station (ts);
COMMENT ON TABLE weather_station IS 'Davis station and outdoor AirLink archive records from WeatherLink, metric; kept indefinitely';

CREATE VIEW weather_station_daily AS
SELECT ts::date                                                         AS day,
       min(temp_lo_c) FILTER (WHERE sensor = 'iss')                     AS temp_min_c,
       max(temp_hi_c) FILTER (WHERE sensor = 'iss')                     AS temp_max_c,
       sum(rain_mm) FILTER (WHERE sensor = 'iss')                       AS rain_mm,
       max(wind_hi_ms) FILTER (WHERE sensor = 'iss')                    AS wind_hi_ms,
       sum(solar_wm2::numeric * interval_s) FILTER (WHERE sensor = 'iss') / 3.6e6 AS sun_kwh_m2,
       sum(interval_s) FILTER (WHERE sensor = 'iss' AND solar_wm2 IS NOT NULL) / 864.0 AS sun_coverage_pct,
       sum(pm2p5_ugm3 * interval_s) FILTER (WHERE sensor = 'airlink')
         / nullif(sum(interval_s) FILTER (WHERE sensor = 'airlink' AND pm2p5_ugm3 IS NOT NULL), 0) AS pm2p5_avg_ugm3,
       max(pm2p5_ugm3) FILTER (WHERE sensor = 'airlink')                AS pm2p5_max_ugm3
FROM weather_station
GROUP BY 1;
COMMENT ON VIEW weather_station_daily IS 'Measured weather per local day: temperature range, rain, gusts, sunlight (when the solar sensor is fitted) and PM2.5';
