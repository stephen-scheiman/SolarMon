# SolarMon

Monitors an OutBack solar system through the MATE3s UDP data stream. See [docs/DESIGN.md](docs/DESIGN.md).

**Status** (see the [milestones](docs/DESIGN.md#11-milestones)):

- ✅ M1 decoder and capture, M2 own PostgreSQL database, M3 live dashboard (2026-11-27)
- ✅ M4 history, energy and events; M5 running as a background service with nightly backups (2026-11-29)
- 🚧 M6 Raspberry Pi collector and cloud server: live since 2026-12-12. The MATE3s streams to the Pi, which polls Modbus and forwards everything over Tailscale to SolarMon on a free Google Cloud VM ([setup](docs/CLOUD_VM.md)); the Mac is no longer needed. Left: an internet-outage test and cabling the Pi
- ✅ iPhone app with home- and lock-screen widgets (2026-12-15): battery, power flow, solar, generator and alerts at a glance, over Tailscale ([ios/](ios/README.md))
- ✅ M7 weather and solar performance (2026-11-30): modeled sunlight, the Davis station and AirLink, and each array judged against its own clear days. A model built from each array's tilt, direction and size waits for those measurements.
- Modbus recovers within seconds of a network drop, instead of the MATE3s's 2-hour timeout (2026-11-30)

## Setup

Keep the virtualenv outside the repo:

```bash
cd ~/Code/solarmon && python3 -m venv ~/.venvs/solarmon && ~/.venvs/solarmon/bin/pip install -e ".[dev]"
```

## Use

First time only, create SolarMon's own database (a separate PostgreSQL cluster in
`~/Library/Application Support/SolarMon/pgdata`; needs `brew install postgresql@18`):

```bash
solarmon db init
```

Then:

```bash
solarmon run                         # dashboard at http://localhost:8080 + terminal panel; readings saved every 5 s
solarmon run --format lines          # one line per packet, plus events
solarmon run --format json           # full decoded packets as JSON lines
solarmon run --no-db                 # don't use the database
solarmon run --no-web                # no dashboard (or --web-port 8081 to move it)
solarmon db status                   # is it running, row counts, size
solarmon db psql                     # SQL prompt; try: SELECT * FROM v_latest_charge_controllers;
solarmon db backup                   # pg_dump to ~/Library/Application Support/SolarMon/backups
solarmon service install             # run in the background now and at every login (launchd); also nightly backups
solarmon service status | restart | logs | uninstall
solarmon db start | stop | migrate
solarmon db rollup                   # rebuild 1-minute history, generator runs and daily summaries (add --apply-retention to drop expired days now)
solarmon replay FILE [--speed 10]    # replay a .jsonl capture (or a prototype-format log); --speed 0 = instant
solarmon replay FILE --udp 127.0.0.1:57028   # send a capture over UDP to `solarmon run --port 57028`
solarmon decode FILE --strict        # decode a capture to JSON lines; exit 1 on any decode error
solarmon info                        # show paths and settings
```

The dashboard has four screens: **Live** (power flow), **History** (charts over 1 hour to 90 days, drag to zoom), **Energy** (daily totals, generator runs, a solar heat-map) and **Events** (the full, filterable event log). History, Energy and Events need the database. While `solarmon run` is running it rolls 1-second data up into 1-minute history every minute and, after 30 days (`[storage] full_detail_days`), drops the 1-second detail once that day's summary is complete.

Raw datagrams are also saved to `~/Library/Application Support/SolarMon/raw/`. If the database is unreachable, readings are spooled to `spool/pending.jsonl` there and written once it's back.

While `solarmon run` is running it keeps the Mac from idle-sleeping (a sleeping Mac misses the stream); the display can still turn off. Turn this off with `keep_awake = false` under `[system]`. A laptop still sleeps if its lid is closed.

The MATE3s must be set to send its data stream to this Mac on UDP port 57027. Optionally, turn on Modbus at the MATE3s and set `[modbus] enabled = true`: SolarMon then also reads the generator's frequency and the Radian's module temperatures every 5 s (read-only). Only one program can listen on that port at a time.

Set `[site] latitude` and `longitude` to have SolarMon fetch modeled sunlight for the site from Open-Meteo every 15 minutes (free, no account; the location is the only thing sent). It appears on History, on Energy as peak sun hours per day and solar output per sun hour, and on the System tab. With `[weatherlink] api_key` and `api_secret` set, it also pulls the Davis station's 5-minute records and the outdoor AirLink's PM2.5 from WeatherLink every 15 minutes, catching up after outages (past data needs a Pro plan); measured sunlight replaces the model once a Davis solar sensor is fitted. From those, the Energy screen judges each array on clear days against its own clear-day history (and against the other array), leaving out days when the battery was full and the controllers were throttling. A clear day below 85% of normal, or one array lagging the other on two clear days in a row, is logged as an event (Events → Solar performance).

Settings: `~/Library/Application Support/SolarMon/config.toml`. See [config.example.toml](config.example.toml) for every option. The environment variables `SOLARMON_HOME` and `SOLARMON_UDP_PORT` override it.

## Running in the background

`solarmon service install` hands the database and SolarMon over to launchd: both start at login and are restarted if they stop, the Mac is kept awake while SolarMon runs, and the dashboard stays at http://localhost:8080. Events, warnings and a status line every 15 minutes go to `~/Library/Application Support/SolarMon/logs/solarmon.log` (`solarmon service logs` follows it). The **System** tab shows whether everything is healthy.

Backups run nightly at 03:30 (`[backup]` in config.toml) and the newest 14 are kept in `~/Library/Application Support/SolarMon/backups`. To restore one into the running database:

```bash
"$(brew --prefix postgresql@18)/bin/pg_restore" --clean --if-exists -h "$HOME/Library/Application Support/SolarMon/run" -p 5433 -d solarmon ~/Library/Application\ Support/SolarMon/backups/solarmon-YYYYMMDD-HHMMSS.dump
```

To stop using the service and go back to running `solarmon run` yourself: `solarmon service uninstall`.

## Collector + server (milestone 6)

SolarMon can also run split in two: a **collector** at home (`solarmon edge`, e.g. on a Raspberry Pi) that receives the stream, buffers it on disk and forwards it, and a **server** elsewhere (`solarmon run` with `[udp] enabled = false` and `[ingest] tokens`) that stores it and serves the dashboard. Nothing is lost while the internet is down; the backlog is sent when it comes back. See [docs/RASPBERRY_PI.md](docs/RASPBERRY_PI.md) and the commented sections at the end of [config.example.toml](config.example.toml).

```bash
solarmon token                              # a new collector token (put it in both configs)
solarmon edge                               # run the collector in the foreground
solarmon service install --role edge        # run it in the background (systemd on Linux, launchd on macOS)
```

To move existing history to a new server: `solarmon db backup` here, then on the server `pg_restore --clean --if-exists -h <home>/run -p 5433 -d solarmon <dump>`.

## Tests

```bash
~/.venvs/solarmon/bin/pytest
```

The database tests (`tests/test_db.py`) create a throwaway PostgreSQL cluster in a temp folder and remove it afterwards; they're skipped if PostgreSQL isn't installed.
