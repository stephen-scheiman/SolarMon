# SolarMon — Design Document

**Status:** Draft v0.1 · 2026-11-27
**Scope:** A local Python application that receives the OutBack MATE3s UDP data stream, decodes it, stores it in its own PostgreSQL instance in human-readable form, and shows the system live in a polished dashboard.

---

## 1. Goals and non-goals

### Goals
1. **Reliable capture.** Receive every UDP packet from the MATE3s and never lose data because the UI is closed, the browser is busy, or the database is briefly unavailable.
2. **Correct decoding.** Turn each device record into real engineering values (volts, amps, kWh, %, °C) and named states ("Bulk", "Inverter On", "AC Use"). The decoder is table-driven from the OutBack application note and covered by tests.
3. **Human-readable storage.** A dedicated PostgreSQL instance where a person can run `SELECT * FROM inverter_readings` and understand every column without a lookup sheet.
4. **Polished, contextual UI.** Values are shown where they belong physically: on a power-flow diagram (PV → charge controller → battery ↔ inverter ↔ AC source → loads), not as a wall of numbers. History charts and an event timeline sit alongside.
5. **Developable without the live system.** A replay tool feeds recorded packets through the same pipeline.

### Non-goals (for now)
- Sending commands to the MATE3s or changing device settings (read-only monitor).
- Cloud hosting, user accounts, or access from outside the home network.
- Supporting device types not in this installation (FX-class inverters are decoded but not a UI priority).

---

## 2. The installation, as observed

From the prototype's log (121 packets, 2026-08-08/09, kept as `tests/fixtures/solar_log_2026-08.txt`) and live captures on 2026-11-27 (`tests/fixtures/capture_2026-11-27*.jsonl`), the system currently reporting is:

| HUB port | Device type | Device | Notes |
|---|---|---|---|
| 01 | 6 | Radian-class (GS) inverter | Split-phase L1/L2, 120 Vac nominal, 48 V battery |
| 02 | 3 | FLEXmax charge controller **"Shop Panels"** | **Added after August.** Higher-voltage string: ~100 V × 3 A ≈ 300 W at 09:15 |
| 03 | 3 | FLEXmax charge controller **"Post Panels"** | Reports tenths of amps and daily Ah, so not an MX60. ~67 V × 19 A ≈ 1.3 kW at 09:15 |
| 04 | 4 | FLEXnet DC battery monitor | **Shunt A = net battery current.** Shunts B and C are unused (they read ~0.2 A of noise and are hidden) |

**Battery bank:** 440 Ah, 48 V nominal, **LiFePO4** (assumed 16S).

**Off-grid only.** The only AC source is a generator on the Radian's GEN (AC2) input; there is no grid connection. The UI labels the AC source "Generator" and hides grid and sell fields.

**Generator auto start.** The generator is started automatically by the Radian's relay output (AGS). Misc bit 32 (relay on) is set while a start is requested: on 2026-11-29 Misc went from `076` to `108` (64 + 32 + 8 + 4) for the whole run, while the hand-started runs on 2026-11-27 left it at `076`. With `[system] generator_auto_start_relay = true` the generator card shows "Starting" (relay on, no AC yet), "Auto start" or "Manual start", and relay changes are logged as `generator_start` / `generator_stop` events. Bits 4 and 8 are set in every packet and aren't defined in the app note. The UDP stream carries **no AC frequency**; only the out-of-range warning bits (AC input freq high/low), which have stayed 0.

**No battery temperature sensor.** The FNDC reports a constant `08` (−2 °C); this is not a real reading, so temperature is hidden and not stored (`[battery] temperature_sensor = false`).

These installation facts live in `config.toml` (§5.4, `config.example.toml` in the repo), not in code: `[devices]` names, `[shunts]` roles, `[battery] capacity_ah`.

Multiple charge controllers are first-class: each is its own device keyed by port, and the UI shows a combined "solar total" as well as per-controller detail.

Observed in the sample:
- Inverter mode is always `02 Inverter On`, AC mode `00 No AC`, Misc `076` (bit 64 = AC2/GEN input selected). Confirmed: the system is **off-grid, generator only**.
- The FNDC "extra data" field cycles through types 0–13, one per packet, with the +64 sign bit in use. Slow values (daily Ah/kWh, days since full, min SOC) have to be accumulated across packets, not read from one.
- Packets arrive at about **1 per second**.

---

## 3. Data source: the MATE3s UDP stream

### 3.1 Transport
- The MATE3s sends UDP datagrams to this Mac on **port 57027** (the "Data Stream" setting on the MATE3s).
- One datagram carries one record per connected device.

### 3.2 Packet framing (observed)
```
[0090EA-E0FC3F]<01,6,02,00,...,076,000><03,3,00,10,...,0006,00><04,4,0026,...,08,08>
 └── MATE3s MAC ┘└── one <...> group per device on the HUB ─────────────────────────┘
```
- The leading `[MAC]` tag identifies the sending MATE3s.
- Each `<...>` group is a comma-separated record. The **first two fields are port and device type**, which tell the decoder how to read the rest.
- The datagram has **no date/time**; the app timestamps on receipt.
- **There is no checksum in the UDP records**, unlike the SD-card format in the app note. Field counts are 22 (Radian), 14 (CC), 12 (FNDC). Validation is by field count and range checks instead.
- Some datagrams are MATE3s debug text rather than data. Two kinds have been seen, and both are classified as `mate_log` (status `ignored`):
  - ` 9:15:42 Post 204 <ip> obpre.net/Pg duration 381 Timeout 15`: cloud (OPTICS RE) upload results, about every 30 s.
  - `Open(config.xml,w) -> 7074a9d0 [925189187]`: config file writes.

  Any other non-data payload is classified as `unknown` (status `error`), so new message types show up instead of being silently dropped.

**Design rule:** the parser must not assume a fixed position or count of groups. It dispatches on the device-type field so that adding or removing a device (or a second inverter) needs no code change.

### 3.3 Field maps (UDP, no checksum)

**Radian inverter (type 6), 22 fields**

| # | Field | Raw | Decoded |
|---|---|---|---|
| 0 | Port | `01` | int |
| 1 | Device type | `6` | — |
| 2–5 | L1 inverter / charger / buy / sell current | `XX` | A |
| 6–8 | L1 grid in / gen in / output voltage | `XXX` | V (×2 if Misc bit 128) |
| 9–12 | L2 inverter / charger / buy / sell current | `XX` | A |
| 13–15 | L2 grid in / gen in / output voltage | `XXX` | V (×2 if Misc bit 128) |
| 16 | Operating mode | `XX` | Table 8 label |
| 17 | Error code | `XXX` | bitfield → Table 9 labels |
| 18 | AC mode | `XX` | Table 10 label |
| 19 | Battery voltage | `XXX` | ÷10 → V |
| 20 | Misc | `XXX` | bitfield → AUX on, relay on, AC1/AC2 selected, 120/230 V |
| 21 | Warning code | `XXX` | bitfield → Table 12 labels |

**Charge controller (type 3), 14 fields**

| # | Field | Decoded |
|---|---|---|
| 0–1 | Port, device type | — |
| 2 | Unused | — |
| 3 | Charger current (whole A) | combined with #7 → A to 0.1 |
| 4 | PV current | A |
| 5 | PV voltage | V |
| 6 | Daily kWh | ÷10 → kWh |
| 7 | Charger current tenths | 0.x A |
| 8 | AUX mode | Table 14 label + `aux_active` (value ≥ 64) |
| 9 | Error code | bitfield → Table 15 |
| 10 | Charger mode | Table 16 (Silent/Float/Bulk/Absorb/Equalize) |
| 11 | Battery voltage | ÷10 → V |
| 12 | Daily Ah | Ah (`9999` = not supported) |
| 13 | Unused | — |

**FLEXnet DC (type 4), 12 fields**

| # | Field | Decoded |
|---|---|---|
| 0–1 | Port, device type | — |
| 2–4 | Shunt A / B / C current | ÷10 → A, sign from status flags 8/16/32 |
| 5 | Extra data identifier | type = id & 63, negative if id ≥ 64 (Table 18) |
| 6 | Extra data | scaled per type: Ah ×1, kWh ÷100, days ÷10, SOC % |
| 7 | Battery voltage | ÷10 → V |
| 8 | State of charge | % |
| 9 | Shunt enable flags (3 chars, A B C) | `0` = enabled |
| 10 | Status flags | charge params met, relay state/mode, shunt signs |
| 11 | Battery temperature | value − 10 → °C; `99` = no sensor |

FX-class inverter (type 2) is decoded per Tables 1–6 of the app note for completeness.

### 3.4 Derived values
Computed in the decoder, stored alongside raw-derived values, and labelled as estimates in the UI:

| Value | Formula | Caveat |
|---|---|---|
| PV power | PV V × PV A | 1 A resolution on PV current |
| Charge power | CC battery V × charger A | |
| Inverter output power per leg | output V × inverter A | 1 A resolution; no power factor |
| Load current per leg | inverter A + buy A − charger A | Approximation from app-note semantics |
| Battery net power | FNDC V × signed shunt A current | Shunt A is the battery shunt |
| Battery Ah remaining | SOC × 440 Ah | Uses the FNDC's own SOC |
| Time to full / empty | Ah to full (or remaining) ÷ shunt A current | Shown only when \|current\| ≥ 0.5 A; ignores absorb taper and load changes |

---

### 3.5 Battery voltage bands (LiFePO4, 16S, 48 V nominal)
Used for colour on the dashboard and for low/high voltage events. Thresholds are configurable; these defaults assume 3.0–3.55 V per cell.

| Band | Pack voltage | Colour |
|---|---|---|
| Critical low | < 48.0 V (3.00 V/cell) | red |
| Low | 48.0 – 51.2 V | amber |
| Normal | 51.2 – 55.2 V | green |
| Charging high | 55.2 – 56.8 V (absorb) | blue |
| Over-voltage | > 56.8 V (3.55 V/cell) | red |

LiFePO4 voltage is flat across most of its charge range, so **SOC from the FNDC is the primary charge indicator** and voltage is secondary.

### 3.6 Second source: Modbus/TCP (SunSpec), added 2026-11-29

The UDP stream has no AC frequency, AC input details or inverter temperatures. The MATE3s also serves OutBack's SunSpec map over Modbus/TCP on port 502 (turned on at the MATE3s itself; the OPTICS RE configuration only shows the port). The map at register 40000 has: common (1), OutBack system (64110), MATE3s (64120), standard split-phase inverter (102, whose frequency field the MATE3s leaves unfilled), grid-support blocks (120–145), Radian real time (64115) and configuration (64116), each charge controller (64111/64112) and the battery monitor (64118/64119).

SolarMon reads only **model 64115** (Radian real time), every 5 s (`[modbus]` in config.toml; `modbus.py`). Fields used, as confirmed against live values: AC input frequency (offset 34, scale factor at offset 4 = −1, so 600 = 60.0 Hz; 0 with no AC), AC input voltage (35), input state and selection (36, 33), min/max AC input voltage (37, 38), temperature-compensated charge target (23, scale factor at 1), and the left/right power modules' transformer, capacitor and FET temperatures (26–31, °C; stored in °C, shown in °F on the dashboard). −32768 means "not implemented".

SolarMon only ever sends function 3 (read holding registers); a test checks this. Modbus/TCP has no authentication, so anything on the network could also *write* MATE3s settings while it is on.

**Stale connections (added 2026-11-30).** When the network drops in the middle of a Modbus connection, the MATE3s keeps the dead connection open and won't serve a new one until its own TCP timeout gives up. That took exactly 2 hours on 2026-11-30 (13:41–15:42); only restarting the MATE3s cleared it sooner. So the poller remembers the local port of the last connection that worked and always reconnects from that port. Seeing a new connection on the address pair of one it thinks is open, the MATE3s answers for the old one, this computer resets it (standard TCP behaviour, RFC 5961 §4), and the next try gets in, so Modbus is back seconds after the network. After an error the poller resets its own side (SO_LINGER 0) so the port is free again at once, and falls back to a new port, remembered in turn, if the old one is busy. The port lives only in memory: a SolarMon restart closes the connection properly while the network is up.

---

## 4. Architecture

```
            MATE3s ──UDP :57027──┐
                                 ▼
┌────────────────────────── solarmon (one Python process, asyncio) ──────────────────────────┐
│                                                                                             │
│  Receiver ──raw──▶ Decoder ──Reading objects──▶ Hub (in-memory pub/sub + latest state)     │
│     │                                             │                 │                       │
│     └──▶ raw_packets queue                        ▼                 ▼                       │
│                                          DB Writer (batched)   Live API (WebSocket)         │
│                                                   │                 │                       │
│                                                   ▼                 │   REST: history,      │
│                                          PostgreSQL (own instance)  │   events, daily       │
│                                                   ▲                 │                       │
│                                          Rollup job (1-min, daily)  │                       │
└─────────────────────────────────────────────────────────────────────┼───────────────────────┘
                                                                      ▼
                                                     Browser dashboard (localhost / LAN)
```

### 4.1 Components

| Component | Responsibility |
|---|---|
| **Receiver** | `asyncio` UDP endpoint. Stamps each datagram with receive time (UTC), keeps it as raw text, and hands it on. Does no parsing, so it can't crash on bad data. |
| **Decoder** | Pure functions: `decode_packet(text, ts) -> Packet`. Splits groups, dispatches on device type, applies tables/scales, returns typed records (`InverterReading`, `ChargeControllerReading`, `BatteryMonitorReading`). Unknown types or bad field counts produce a `DecodeError` record rather than an exception. No I/O. |
| **Hub** | Holds the latest reading per device and the accumulated FNDC extra-data values; fans readings out to subscribers. Also detects **events**: mode changes, errors/warnings set or cleared, AUX on/off, device appearing or going silent. |
| **DB Writer** | Buffers datagrams and events and writes them every 5 s (or 500 datagrams), one transaction per batch, with `INSERT … ON CONFLICT DO NOTHING` so a replayed batch can't duplicate rows. If Postgres can't be reached, the batch is appended to `spool/pending.jsonl` (raw datagrams + events); when the database is back the spool is re-decoded and written first. A batch the database *rejects* goes to `spool/rejected.jsonl` instead of blocking the spool. SIGTERM and Ctrl-C both flush the last batch. |
| **Live API** | FastAPI app on Uvicorn, running in the same event loop (its own signal handling is off, so solarmon's shutdown flushes the database first). `GET /` serves the page; `GET /api/live` returns the current view; `/ws/live` sends the full view with 15-minute trends on connect, then the view plus one trend sample every second. `GET /api/history`, `/api/energy` and `/api/events` serve the M4 screens from the database (see §6.2); `GET /api/weather` serves the Live page's weather strip. |
| **Rollup job** | `db/rollup.py`. Once a minute (in a worker thread inside `solarmon run`): re-aggregates the last few minutes into the `*_1min` tables, updates generator runs and today's `solar_daily` and `daily_summary` rows, and finishes yesterday's after midnight. On start-up it catches up on anything missed. Hourly it applies retention. `solarmon db rollup` rebuilds everything from the detail that exists. |
| **Replay tool** | `solarmon replay <file> [--speed 10x]` sends recorded raw packets to the UDP port, or straight into the decoder. It can also read the early prototype's log format. |

### 4.2 Why a single process
At about 1 packet per second the load is trivial. One process with asyncio tasks keeps deployment simple (one launchd service) while the internal boundaries (queues between tasks) still separate the parts. If the UI ever needs to restart independently, the receiver and writer can move into their own service without code changes, because they only talk through the Hub interface.

---

## 5. Data model (PostgreSQL)

### 5.1 Principles for "human readable"
- **Descriptive snake_case column names with units**: `battery_voltage_v`, `pv_current_a`, `daily_energy_kwh`.
- **Real units in `numeric` columns**: `52.8`, not `528`.
- **States stored as text labels** (`'Inverter On'`, `'Bulk'`, `'AC Use'`), with the raw code kept in a `_code` column next to them.
- **Bitfields stored as text arrays**: `errors = '{Over Temp,Backfeed}'`, empty array when clear, plus the raw integer.
- **`timestamptz`** for all times; a `local_time` view column in the configured time zone.
- **Views for everyday questions** (`v_latest`, `v_today`, `v_daily_summary`) so ad-hoc SQL stays short.

### 5.2 Schema (as built in M2)
The full definition is [`src/solarmon/db/migrations/001_init.sql`](../src/solarmon/db/migrations/001_init.sql); every table and its odd columns carry SQL comments.

| Table | Contents | Key |
|---|---|---|
| `raw_packets` | every datagram as received: time, source IP, kind (`data`/`mate_log`/`unknown`), status, payload, decode errors | `received_at` (µs); partitioned by day |
| `inverter_readings` | Radian/FX: mode, AC state, battery V, per-leg `l1_*`/`l2_*` volts, amps and derived watts, errors/warnings as label arrays, AUX/relay | `(port, ts)`; partitioned by day |
| `charge_controller_readings` | PV V/A/W, charge A/W, battery V, charger mode, AUX, faults, daily kWh/Ah | `(port, ts)`; partitioned by day |
| `battery_monitor_readings` | SOC, battery V, **`battery_current_a`/`battery_power_w` from the configured battery shunt**, raw shunt A/B/C, flags, the packet's "extra" value; `battery_temp_c` is NULL when there's no real sensor | `(port, ts)`; partitioned by day |
| `battery_monitor_daily` | FNDC slow values (today's net in/out, min SOC, days since full, accumulated Ah/kWh), latest per local day | `(day, port, metric)` |
| `events` | mode changes, errors/warnings set and cleared, devices offline/online, with human-readable descriptions | `id`; unique on `(ts, port, kind, description)` |
| `devices` | port, model, **name from config.toml**, first/last seen | `port` |
| `code_labels` | every OutBack code→label table, refreshed on each migrate, so the database is self-describing | `(category, code)` |
| `schema_migrations` | applied migration versions | `version` |

Views: `v_devices`, `v_latest_inverter`, `v_latest_charge_controllers`, `v_latest_battery`, `v_battery_today`, `v_solar_daily`, `v_recent_events`. For example, `SELECT * FROM v_latest_charge_controllers;` shows each controller's current reading under its name.

**History tables (as built in M4, 2026-11-29)**, all derived by the rollup job and kept indefinitely:

| Table | One row per | Contents |
|---|---|---|
| `inverter_1min` | inverter per minute | samples, most common mode and AC mode, battery V, load (avg and max, per leg), output V, GEN input V, generator power, charger and inverting current, seconds the AGS relay was on |
| `charge_controller_1min` | controller per minute | most common charger mode, PV V, PV power (avg and max), charge current and power, the daily kWh counter |
| `battery_monitor_1min` | monitor per minute | battery V (avg, min, max), last SOC, current and power. A voltage more than 3 V from the minute's median is left out: the monitor occasionally sends one garbled value (76.7 V on 2026-11-29 01:20, with the inverter reading 50.8 V in the same packet) |
| `solar_daily` | controller per day | kWh (the controller's own counter at its peak), Ah, peak PV W |
| `generator_runs` | generator run | start and stop, `auto` (the Radian relay closed first) or `manual`, run time, kWh from the generator, battery V and SOC at start and stop. A run starts when the relay closes or AC appears on GEN, and ends after 30 s of "off" readings; a gap with no data at all (Mac asleep, stream paused) doesn't end it |
| `daily_summary` | day | solar kWh and peak, battery in/out kWh, load kWh and peak, SOC and voltage range, generator hours, kWh and starts, **data coverage** (seconds with data out of seconds in the day), and stream pauses (gaps over 30 s: count and total). `complete` is false for today |

`inverter_modbus_readings` (one row per Modbus poll, partitioned by day and covered by retention) and `inverter_modbus_1min` (generator frequency and voltage averaged while AC was present, hottest temperature per module part) hold the Modbus values (migration 003).

Energy totals are average power × the seconds actually captured, so a day with low coverage under-counts; its coverage figure says by how much. Views: `v_daily`, `v_generator_runs`, and `v_solar_daily` (now read from `solar_daily`, so it survives retention).

### 5.3 Volume and retention
- About 3 device rows per second, roughly 260k rows/day, about 30–40 MB/day including indexes.
- `raw_packets` and the three reading tables are **range-partitioned by local day** on their timestamp. `solarmon_ensure_partitions(from, to)` creates days as needed; the writer calls it for each new day it sees, including old days when replaying a backlog.
- Retention (configurable, **decided 2026-11-27**): **full 1-second data for 30 days**, 1-minute rollups and daily summaries kept indefinitely, raw packets 30 days. Expiring a day is just dropping its partition. **As built (M4):** the rollup job checks hourly; before dropping a day it re-runs that day's rollups and finishes its summary, and only drops it once the summary is complete. `solarmon db rollup --apply-retention` does the same on demand.

### 5.4 The app's own Postgres instance
- A **dedicated cluster** created with `initdb` from Homebrew `postgresql@18`, separate from the existing `brew services` server on 5432.
- **Data directory:** `~/Library/Application Support/SolarMon/pgdata`. It must **not** be inside iCloud Drive: iCloud syncing a live Postgres data directory will corrupt it. (The repo itself lives at `~/Code/solarmon`, also outside iCloud.)
- **Unix socket only** (`~/Library/Application Support/SolarMon/run`, port number 5433 names the socket file); TCP is off. **Peer authentication**: only the macOS user who owns it can connect. GUI tools can connect through the socket path; `solarmon db psql` opens a SQL prompt.
- The server is always started with `LC_ALL` set. On macOS it otherwise refuses to start ("postmaster became multithreaded during startup") when launched without a locale, e.g. from launchd.
- Server log: `~/Library/Application Support/SolarMon/logs/postgres.log`.
- Managed by the CLI: `solarmon db init | start | stop | status | migrate | psql | backup`. `solarmon run` starts the server and applies pending migrations itself.
- Started at login by its own launchd agent (`com.solarmon.postgres`) from M5.
- Schema migrations are numbered SQL files (`src/solarmon/db/migrations/001_init.sql`, …) applied by a small runner that tracks versions in `schema_migrations`. Device names are re-synced from config.toml on every start.
- `solarmon db backup` writes a `pg_dump` file to `~/Library/Application Support/SolarMon/backups` (or `--out`; iCloud Drive is fine for dumps). Nightly scheduling is M5.

---

## 6. User interface

### 6.1 Approach
**Decided (2026-11-27): browser-based dashboard**, served by the app at `http://localhost:8080`, on this Mac only for now. Access from phones and tablets on the home network is deferred to a later iteration.

**Update (2026-12-15): iPhone app.** With the server on the cloud VM and the phone on Tailscale, a native SwiftUI app (`ios/`) shows the most important parts on one screen: alerts, battery and power flow, solar today, the generator and recent events. It also has home-screen and lock-screen widgets. It reads the same `/api/live` and `/api/energy` as the dashboard. See §11, M6.

Why the browser rather than a native Python GUI: animated SVG power-flow diagrams, smooth charts and responsive layouts are much easier to make polished in the browser. It also needs no packaging, works from any device in the house, and the Python side stays pure backend. The frontend is a small static app (HTML, CSS, a little JavaScript) with no build step and **no external libraries or CDNs** (it works with no internet connection). Sparklines, flow lines and the M4 history, energy and heat-map charts are all hand-drawn SVG (`static/history.js`); no charting library was needed.

### 6.2 Screens

**1. Live: system power flow (home screen)**

```
     ☀ PV ARRAY                                          ⚡ GENERATOR      
     63 V · 9 A · 567 W                                   No AC · AC2 selected
          │                                                       │
          ▼  (animated flow, speed ∝ watts)                       ▼
  ┌──────────────────┐        ┌──────────────┐        ┌──────────────────────┐
  │ CHARGE CONTROLLER│ ─────▶ │   BATTERY    │ ◀────▶ │      INVERTER        │ ─────▶  🏠 LOADS
  │ Bulk · 10.8 A    │        │  65 % (ring) │        │ Inverter On          │         L1 2 A · 242 W
  │ Today 0.3 kWh    │        │  52.7 V      │        │ L1 121 V · L2 121 V  │         L2 3 A · 363 W
  │ 6 Ah             │        │  −2.6 A      │        │ AUX off              │
  └──────────────────┘        │  +13.1 A     │        └──────────────────────┘
                              └──────────────┘
  ─────────────────────────────────────────────────────────────────────────────────────
  Status: ● all devices reporting · last packet 0.8 s ago · no errors · no warnings
```
- Each node is a card placed where it sits physically. Lines carry animated particles whose direction and speed follow real power flow, and are greyed when there is no flow.
- Battery: SOC ring gauge colored by level, with voltage (and its LiFePO4 band), signed current, power, Ah stored and time to full or empty. Temperature is shown only if a real sensor is configured.
- Mode badges use consistent colors (e.g. Bulk amber, Absorb orange, Float green, Silent grey; Inverter On blue, Error red).
- Any active error or warning turns its node's border red or amber and shows the decoded text on the card.
- Sparklines on each card show the last 15 minutes.
- A connection indicator shows packet age; the screen visibly goes "stale" if packets stop (server side, after `stale_after_s`) or if the page loses its connection to solarmon (client side, after 5 s); the page reconnects by itself.
- **As built (M3, revised 2026-11-29):** the layout follows the wiring: the charge controllers feed the Radian GS8048A, not the battery directly, so the inverter is the hub. All the inputs are on the left (the controllers, then the generator), with lines into the inverter's left side; the inverter sits alone in the middle, centered vertically; the battery and the loads are on the right, each with a line from the inverter's right side (layout revised 2026-12-02). On the wide layout the two side columns share a top and a bottom: the battery starts level with the first charge controller (below the solar heading) and the loads end level with the generator; the generator and battery cards are narrower than their neighbours and centered in their columns (2026-12-03). At tablet width the inverter, battery and loads stack in the right column; on a phone everything is one column in that order. The inverter↔battery line is the battery shunt's measured power (it runs toward the battery while charging and away from it while discharging). On a narrow window the cards stack and the lines are hidden. The recent-events list and "Battery today" card that sat below were removed on 2026-12-03 (the Events tab has the full list; the battery card has today's energy in and out). Each charge controller card also shows **today's peak** PV output, the inverter card today's peak total input (solar + generator + battery discharge), the generator card its peak output on days it has run, and the loads card the day's highest load, each with when it happened; the loads card also shows today's load energy and average (the same 1-second sum as the daily rollup, so it matches the Energy screen); the battery card shows today's energy in and out from the battery monitor's own daily counters, and its peak charge and discharge (from the shunt's power) (added 2026-12-02; tracked in `trends.py`, reset at local midnight, and seeded from today's stored readings at start-up).
- **Card shapes (2026-12-03):** each Live card is drawn as the equipment it measures, with borders, backgrounds and pseudo-elements only, so the readings are unchanged: charge controllers as solar panels (aluminium frame, cell grid, ground-mount legs), the generator as a standby enclosure (overhanging lid, louvres, a pad; the louvres light up and the card glows while it runs), the inverter as a bolted wall box with heat-sink fins, the battery as a case with + and − terminals, and the loads as a house (roof and chimney). The whole battery card is the battery: a liquid fills it from the bottom to the state of charge behind the readings (green, amber below 30%, red below 15%; waves move faster while charging or discharging), with level marks at 25, 50 and 75%.
- **Weather strip (2026-12-03):** a band of sky across the top of the Live page, tinted for day, cloud and night. Left: the Davis station's live reading (°F, a condition word from the model's cloud cover and the station's current rain, humidity, wind and gusts, pressure with its 3-hour trend). It comes from WeatherLink's current conditions, polled every minute (added 2026-12-03; usually 30 s to 3 min old); when that is over 10 minutes old the strip falls back to the newest stored 5-minute record, and to the model's temperature when the station has nothing from the last 2 hours. Middle: today's modeled sunlight (Open-Meteo, 15-minute) against the clear-sky curve for the site, from an hour before sunrise to an hour after sunset, with the latest value and its share of clear sky. Right: today's temperature range and top gust (stored records plus the live reading), sunlight so far against a clear sky, a clear day's total, rain (the station's own daily total while live) and AQI. Served by `GET /api/weather` (`web/weather.py`), which the page polls every minute (`static/weather.js`).

**2. History** (as built in M4)
- Range buttons (1 h, 6 h, 24 h, 7 d, 30 d, 90 d), ← → to move by one range, **Now**, and drag across any chart to zoom. About 720 points per chart: ranges up to ~1 h read the 1-second tables (5 s points), longer ones the 1-minute history.
- Stacked charts on one time axis: solar (total and per controller), battery SOC, battery voltage, battery power (+ charging / − discharging), loads (total, L1, L2), and generator power when there was any. Hovering shows the values at that moment in every chart's legend, with a crosshair across all of them.
- Timeline: charger mode per controller, inverter mode, generator runs (auto and manual shaded differently) and "No data" stretches.
- Gaps in the data (Mac asleep, stream paused) are drawn as gaps and shaded, never interpolated.

**3. Energy** (as built in M4)
- Period buttons (7, 30, 90 days, 1 year) and totals for the period: solar, loads, generator (kWh, hours, starts), battery in/out, average data captured.
- Per-day charts: energy in (solar per controller + generator, stacked) with loads marked; battery in/out; generator run hours; data captured.
- Calendar heat-map of daily solar for the last 12 months.
- Generator runs table (start, run time, kWh, auto/manual, battery at start and stop) and a daily summary table.

**4. Events** (as built in M4)
- The full event log, newest first and grouped by day, filterable by kind (mode changes, generator, errors and warnings, data stream and devices, AUX, other), device, severity and text, with "Show older events".
- Mode changes show how long the new mode lasted.

**5. System** (as built in M5)
- Devices on the HUB (port, name from config, model, online, last seen); data stream (MATE3s address, packet rate, last packet, decode errors); database (server, schema, size, writer and rollup status, how far back 1-second detail and 1-minute history go, spooled/rejected); backups (last, schedule, how many kept, folder and the machine it's on); Modbus; storage (the server's name and system, disk space and paths, with `~` for the home folder). Refreshes every 5 s. Device names are edited in config.toml, not on the page.

### 6.3 Visual design
- Dark theme by default (it's often viewed glanceably, sometimes at night), with a light theme.
- One accent color per energy domain: solar (amber), battery (green), AC/inverter (blue), generator (violet).
- Large, readable numerals (tabular figures), units in a lighter weight, and no more than 3–4 numbers per card. The details go into a hover or tap panel.

---

## 7. Project layout

```
solarmon/
├── pyproject.toml
├── README.md
├── docs/DESIGN.md
├── src/solarmon/
│   ├── __main__.py          # CLI: run, replay, decode, import-log, info (db ... from M2)
│   ├── config.py            # settings (TOML file + env overrides)
│   ├── capture.py           # asyncio UDP receiver, raw JSONL recorder, capture/legacy-log readers
│   ├── display.py           # terminal panel / line / JSON output (M1 stand-in for the dashboard)
│   ├── decoder/
│   │   ├── packet.py        # framing, dispatch by device type, MATE log detection
│   │   ├── inverter.py      # Radian + FX/FXR
│   │   ├── charge_controller.py, flexnet_dc.py
│   │   ├── common.py        # field/checksum helpers, Reading base class
│   │   └── tables.py        # all OutBack code → label tables
│   ├── hub.py               # latest state, FNDC accumulation, event detection
│   ├── derived.py           # battery current/power, Ah remaining, time to full/empty
│   ├── db/
│   │   ├── instance.py      # initdb / pg_ctl management
│   │   ├── migrate.py       # migration runner, reference labels, device names
│   │   ├── rows.py          # readings → table rows
│   │   ├── writer.py        # batched inserts + spool on failure
│   │   ├── rollup.py        # 1-minute history, generator runs, daily summaries, retention
│   │   ├── seed.py          # restore recent events and daily values at start-up
│   │   └── migrations/      # 001_init.sql, 002_history.sql
│   ├── power.py             # keep the Mac awake while running (caffeinate)
│   ├── web/
│   │   ├── app.py           # FastAPI: page, /api/live, /ws/live; embedded Uvicorn
│   │   ├── view.py          # live view model (what the page shows)
│   │   ├── trends.py        # 15-minute sparkline series and today's peaks (per controller, inverter input, generator, loads, battery in and out) and today's load energy, seeded from the database
│   │   ├── history.py       # /api/history, /api/energy, /api/events queries
│   │   ├── weather.py       # /api/weather: station now, today's modeled sunlight vs clear sky
│   │   └── static/          # index.html, app.css, app.js (live), weather.js (weather strip), history.js (History, Energy, Events)
│   └── replay.py
├── ios/                     # iPhone app and widgets (SwiftUI; project.yml → XcodeGen)
└── tests/
    ├── fixtures/            # live captures + the prototype's August log
    └── test_decoder.py, test_packet.py, test_hub.py, test_config_and_derived.py, test_db.py, test_web.py,
        test_power.py, test_rollup.py, test_history_api.py (conftest.py: the throwaway database cluster)
```

The early prototype (`main.py`, `datapipe.py`, `sql_stuff`, `solar_log.txt`) was removed after M1; it remains in git history (commit `40d1886`). Its August log is kept as a test fixture.

---

## 8. Technology choices

| Concern | Choice | Reason |
|---|---|---|
| Python | 3.13 (3.14 if all dependencies support it) | Current; asyncio-native |
| Env and packaging | `pyproject.toml` + a plain venv at `~/.venvs/solarmon` (editable install) | No extra tooling; venv kept outside the repo |
| Web/API | FastAPI + Uvicorn + `websockets` | Async, WebSocket support, minimal. Uvicorn needs the `websockets` package for WebSockets |
| DB driver | psycopg 3 (async, `COPY` support) | Maintained, fast bulk insert |
| Database | PostgreSQL 18 (Homebrew, already installed) | Dedicated cluster per §5.4 |
| Config | TOML file at `~/Library/Application Support/SolarMon/config.toml` | |
| Frontend | Static HTML/CSS/JS, hand-drawn SVG for the diagram and sparklines | No Node toolchain, no CDN |
| Tests | pytest, hypothesis for decoder fuzzing | |
| Service | launchd agents for `solarmon run` and the Postgres cluster | Starts at login, restarts on crash |

---

## 9. Reliability and error handling

| Situation | Behavior |
|---|---|
| Malformed or unknown record | Logged, kept in `raw_packets` with status `error`; the rest of the datagram is still decoded |
| Out-of-range value (e.g. SOC > 100) | Stored as NULL with a decode warning |
| Postgres down | Writer spools to a local JSONL file and replays it on reconnect; the live UI keeps working |
| No packets for 30 s (`stale_after_s`) | Hub marks devices stale and the UI shows "No data". A pause of the whole stream (every device silent at once) is logged as **one** event when data returns ("Data stream paused for 40 s"), not an offline and an online event per device. A pause over 60 s also logs "Data stream stopped" at the 60 s mark and "Data stream resumed after …" when it ends. Shorter gaps are ignored everywhere (live view, events, log, daily pause count): the MATE3s drops off the network for 3–20 s now and then even on a good wired link, often in steps of about 2 min 12 s (2026-11-30 and 12-01), which looks like its firmware rather than the cabling. The threshold was 10 s until 2026-12-01. |
| One device goes quiet while others report | `device_offline` event for that device, `device_online` when it returns |
| Device disappears from the stream | `device_offline` event; it reappears automatically |
| App restart | Ingestion resumes; gaps are visible in charts rather than interpolated |
| MATE3s IP changes | Irrelevant: we listen on all interfaces; source IP is recorded |
| MATE3s Modbus unreachable | The poller reports it in the footer and on `/api/live`, and retries with backoff (5 s doubling to 60 s), from the same local port so the MATE3s drops a connection left dead by a network outage (§3.6). Outages shorter than `stale_after_s` log only at debug level and keep the last reading on screen; a longer one logs one warning when it reaches that length and one when Modbus is back. The UDP side is unaffected. Readings taken while the database is down are spooled like everything else. |
| Mac goes to sleep | A sleeping Mac doesn't receive the stream. Before 2026-11-29 the Mac idle-slept after a minute and only woke for ~30 s every ~15 min overnight (Power Nap), so only ~25% of seconds were captured; every gap matched a sleep in `pmset -g log`. `solarmon run` now holds a "prevent idle system sleep" assertion through `/usr/bin/caffeinate -i -w <pid>` for as long as it runs (`[system] keep_awake`, default on). The display can still sleep; closing a laptop's lid still sleeps the Mac. |

Logs go to `~/Library/Application Support/SolarMon/logs/`: `solarmon.log` (service mode: events, warnings, a status line every 15 minutes; rotated at 5 MB, 5 kept), `postgres.log`, and `service.out.log`/`service.err.log` (anything launchd captures, e.g. a crash). The prototype's text log is replaced by the `raw_packets` table.

---

## 10. Testing strategy
- **Decoder unit tests** for each device type, using (a) the app-note worked examples adapted to the no-checksum UDP form and (b) real packets from the live captures and the prototype's August log, asserting fully decoded values.
- **Property tests:** random field values within documented ranges round-trip correctly. Random garbage never raises out of `decode_packet`.
- **Hub tests:** event detection (mode change, error set/clear), FNDC extra-data accumulation including negative values.
- **DB tests** against a throwaway cluster: migrations apply cleanly, writer batching, spool and replay.
- **End-to-end:** the replay tool drives a full run; the UI is checked against expected values.

---

## 11. Milestones

| # | Milestone | Done when |
|---|---|---|
| M1 ✅ | **Decoder + capture** (done 2026-11-27) | `solarmon run --no-db` prints decoded readings from the live stream; decoder tests pass; raw packets are recorded to a file for replay |
| M2 ✅ | **Own Postgres + storage** (done 2026-11-27) | `solarmon db init` creates the cluster; migrations run; live data lands in readable tables; spool-on-failure works |
| M3 ✅ | **Live dashboard** (done 2026-11-27) | Power-flow screen updates every second from the WebSocket, with stale detection |
| M4 ✅ | **History, energy, events** (done 2026-11-29) | Charts, mode timeline, daily energy, event log; generator runs (run time, kWh, starts, battery at start/stop); daily data coverage; rollups and retention running |
| M5 ✅ | **Run as a service** (done 2026-11-29) | launchd agents, nightly backups, System screen; survives reboot |
| M6 🚧 | **Pi collector + cloud server** (software built 2026-11-29; Pi collector and cloud server live 2026-12-12 on a free Google Cloud VM; the Mac is out of the loop; the internet-outage test and cabling the Pi are left) | A Raspberry Pi at home collects the UDP stream and Modbus and forwards them to SolarMon on a small cloud server; no gaps through internet outages; dashboard reachable from your devices anywhere over Tailscale; the Mac is no longer needed |
| M7 ✅ | **Weather and solar performance** (done 2026-11-30; the physical model waits for the arrays' tilt, direction and size) | Each array's output compared with the sunlight it got (modeled, then measured once the Davis solar sensor is in), plus the two arrays compared with each other; underperformance flagged; outdoor temperature, wind, rain and smoke shown alongside the solar history |
| Later | alerts (low SOC, errors, generator start) as macOS notifications or push; CSV export |

**As built (M5):** `solarmon service install` sets up two launchd agents in `~/Library/LaunchAgents`: `local.solarmon.postgres` runs `postgres -D <data dir>` in the foreground (launchd owns and restarts it; `solarmon db start/stop` refuse while it does), and `local.solarmon` runs `solarmon run --service` (KeepAlive, restarted at most every 10 s, ProcessType Interactive so macOS doesn't throttle it). Both start at login; for the Mac to come back by itself after a power cut, turn on automatic login and "Start up automatically after a power failure". `solarmon run --service` logs to a rotating file instead of the terminal, waits for the database agent rather than starting its own server, and keeps the Mac awake. Nightly backups (`[backup] time`, default 03:30, newest 14 kept) run inside it with `pg_dump -Fc`; if the Mac was off at that time the backup runs as soon as it's back. `solarmon service status | restart | logs | uninstall` manage it.

### 11.1 Milestone 6 plan: Raspberry Pi collector + cloud server

**Why a collector at home.** The MATE3s only sends its UDP stream to an address on the home network, and Modbus must never be exposed to the internet (it accepts writes without authentication). Sending the UDP stream straight to a cloud server was considered and rejected: it is unencrypted and unauthenticated (anyone could read it or inject fake readings), the MATE3s probably sends to one address only (so there would be no local view), Modbus values would be lost, and every second of an internet outage would be gone for good. A Raspberry Pi at home fixes all of that and lets the Mac leave the loop.

```
MATE3s ──UDP──▶ Raspberry Pi (home, wired to the shop mesh node)     Cloud VM
   ▲             solarmon edge                                         solarmon server
   └──Modbus──── • receives the stream, polls Modbus every 5 s  ──▶    • ingest endpoint
                 • durable on-disk queue (days of outage)      HTTP     • PostgreSQL, rollups, backups
                 • forwards batches every few seconds        over       • dashboard (all five screens)
                 • optional minimal local live page         Tailscale
```

**Roles (one code base):**
- `solarmon edge` (Pi): the existing UDP receiver and Modbus poller, plus a durable queue (SQLite or the existing JSONL spool) and a forwarder. It sends **raw** datagrams and Modbus readings, stamped with the Pi's receive time, so the server keeps one decoder and the full raw record, and late batches land at the right time. Inserts are already idempotent (`ON CONFLICT DO NOTHING`), so resending after a timeout is harmless. About 30 MB/day, so a week-long outage fits easily.
- `solarmon server` (cloud): today's app with an authenticated ingest endpoint (`POST /api/ingest`, token per collector) feeding the existing pipeline (hub, writer, rollups, backups, web). The live view is driven by ingested batches, a few seconds behind real time.

**Network and access:** Tailscale (free personal plan) joins the Pi, the cloud VM, the Mac and phones in one private network. Nothing listens on the public internet; ingest and the dashboard are only reachable on the tailnet. This also delivers the mobile access deferred in M3.

**Hardware (approximate, late-2026 US prices, not yet checked against current listings):**

| Item | Approx. |
|---|---|
| Raspberry Pi 4 or 5, 2–4 GB | $45–60 |
| Power: official USB-C supply, or a 48 V → 5 V / 5 A DC converter running it off the battery bank | $10–20 |
| Storage: high-endurance 32 GB microSD, or a small USB SSD (better for constant writes) | $12–30 |
| Case with cooling | $8–15 |
| Short Ethernet cable | $5 |
| **One-time total** | **about $80–130** |
| Cloud VM: Google Cloud e2-micro, always-free tier (chosen 2026-12-12) | $0 / month |
| Tailscale | free |

A Pi Zero 2 W (~$15) was ruled out: Wi-Fi only, the same kind of link that causes today's stream pauses. The Pi draws about 3–5 W (30–45 kWh a year). Placing it in the shop on the mesh node's Ethernet port, with the MATE3s moved off its Wi-Fi dongle onto the same node, removes both known sources of gaps.

**Work:**
1. Split into `edge` and `server` roles; durable queue and forwarder on the edge; authenticated, idempotent ingest on the server.
2. Linux packaging: systemd units instead of launchd for both roles; `PgInstance` already uses `initdb`/`pg_ctl`, which work on Linux; setup guides for Raspberry Pi OS Lite (64-bit) and the cloud VM.
3. Tailscale setup on Pi, VM, Mac and phone.
4. Move existing history to the cloud database (`pg_dump` / `pg_restore`), then point the MATE3s at the Pi.
5. Optional: a minimal local live page on the Pi for when the internet is down.

**Done when:** the MATE3s streams to the Pi; the cloud dashboard is live within a few seconds; unplugging the internet for an hour leaves no gap in History once it's back; Modbus values still arrive; the Mac can be switched off.

**As built so far (2026-11-29, branch `m6-edge-server`):**
- `solarmon edge` (`edge.py`): UDP receiver and Modbus poller feeding an SQLite queue (`<home>/edge/queue.db`, WAL; each item durable as it arrives). A forwarder POSTs up to 1,000 items at a time every 2 s and deletes them only once the server answers 200; on failure it backs off from 2 s to 60 s and logs once. Items are raw datagrams (`{"k": "raw", "t", "ip", "p"}`) and Modbus readings (`{"k": "modbus", …}`), stamped with the collector's receive time.
- Server: `POST /api/ingest` (`ingest.py`), `Authorization: Bearer <token>` checked against `[ingest] tokens` (constant-time compare). Items are processed in time order through the same pipeline as UDP packets; anything at or before the last accepted time from that collector is skipped, so resends are harmless. `collector_offline` (after 60 s without a batch) and `collector_online` events. `[udp] enabled = false` turns off the receiver; the hub then judges stream pauses and dropped devices by packet time, so a collector's internet outage greys out the cards but doesn't log false "stream stopped" events, and the buffered data fills History afterwards. Modbus values arriving from the collector drive the same cards and charts.
- System tab: a card per collector (connected, how far behind, items received, duplicates skipped). When the server is fed only by a collector (`[udp] enabled = false`), the separate "Data stream" and "Modbus" cards are left out and the collector's card comes first and also shows the MATE3s, packet rate, last packet, packet and decode-error counts, and Modbus readings with the last one's time; its badge says "No stream" or "No Modbus" when one of them stops (2026-12-12). The "Background service" card (launchd/systemd or manual, uptime, keep-awake, log file) was dropped the same day: with the server on a cloud VM it no longer told anyone anything useful.
- Packaging: `solarmon service install --role server|edge` writes systemd user units on Linux (`solarmon-postgres`, `solarmon`, `solarmon-edge`; PostgreSQL stopped with SIGINT for a fast shutdown) and launchd agents on macOS (`local.solarmon.edge` for the collector role). On Linux the data folder is `~/.local/share/solarmon` and the Debian PostgreSQL tools in `/usr/lib/postgresql/<version>/bin` are found automatically. The "database is run by the service" checks now compare data folders, so a second, separate cluster isn't mistaken for the service's.
- Tests: collector → server end to end against a real database (normal delivery, resent batches, an outage with catch-up, wrong token, offline/online events, queue surviving a restart), systemd units, config. Verified on the Mac with a separate server and collector: 28 datagrams live, then 43 sent while the server was stopped, all 71 in the database about 8 s after it came back.
- Setup guides: [RASPBERRY_PI.md](RASPBERRY_PI.md) for the Pi, [CLOUD_VM.md](CLOUD_VM.md) for the cloud server.
- **Pi collector live (2026-12-12):** a Raspberry Pi 5 (2 GB, Raspberry Pi OS desktop on Debian 13, Python 3.13) at 192.168.68.96, on Wi-Fi for now. SolarMon was installed from the repo into a venv without sudo (git, Python and venv came with the desktop image), runs as the `solarmon-edge` systemd user service with linger on, and polls Modbus. Until there is a cloud server it forwards to the Mac (`server_url` by the Mac's `.local` name, so a new Mac address doesn't matter): the Mac's `[web] bind` is `0.0.0.0` so the Pi can reach it, `[ingest] tokens` has the Pi's token, and the Mac's own `[udp]` and `[modbus]` are off, so only one machine polls Modbus. The MATE3s only took the new stream address after a reboot (changing it and turning the stream off and on wasn't enough). The switch cost three short gaps: 12 s while the stream setting was changed, 72 s for the MATE3s reboot and 11 s while both services restarted.
- **Cloud server live (2026-12-12):** `solarmon-vm`, a Google Cloud e2-micro (2 shared vCPUs, 1 GB memory plus 2 GB swap, 30 GB standard disk) in `us-west1-b` on Debian 13, project `solarmon-517601`, set up from the Mac with gcloud. It runs PostgreSQL 18 from the PostgreSQL project's packages (to match the Mac; Debian 13 ships 17) and `solarmon service install --role server`, with the Mac's config (stream receiver, Modbus and keep-awake off). The free tier fits: the database levels off at a few GB, and the live page is about 1–2 MB an hour once compressed (38 MB uncompressed) against a free 1 GB a month of outbound traffic; data from the Pi is inbound and free.
  - **Tailscale** joins the Pi (`solarmon-pi`), the VM (`solarmon-vm`) and the Mac. The Pi sends to `http://solarmon-vm:8080`; the dashboard is at the same address on any signed-in device. UDP 41641 is open to the VM so connections are direct (about 41 ms) instead of relayed (72 ms). SSH is closed to the internet except Google's browser-SSH range, and nothing else is reachable publicly.
  - **Time zone:** the VM must run on Pacific time. Day partitions, daily totals and the backup time follow the machine's local clock; on UTC the database refused every new batch because "today" overlapped a day already in the Mac's history. The refused batches were set aside, not lost, and went back in once the VM and its database were switched to `America/Los_Angeles`.
  - **Power cuts:** hard-resetting the VM right after setup left the systemd units empty (systemd then treats them as masked) and the database's settings file torn. Unit files, the database settings and the writer's spool are now flushed to disk before they count as written (commit 316b483).
  - **The move:** the Mac's server was stopped so the Pi held its data, the database went across with `pg_dump`/`pg_restore` (58 MB compressed, about 5 minutes to load), then the Pi was pointed at the VM and sent its 1,053 held items within 3 s. Row counts, every daily total and every generator run matched the Mac's, and there is no gap over 5 s in the stream. The Mac's service was then uninstalled; its data stays on the Mac.
- **iPhone app (2026-12-15):** a SwiftUI app in `ios/` (iOS 17+), with the Xcode project generated from `ios/project.yml` by XcodeGen.
  - **Screen:** alerts when something needs a look (no data, device errors, a controller offline, SOC under 40 % or 20 %, battery voltage critical or over, a generator start waiting for AC); an SOC ring with watts in or out, time to full or empty and the voltage band; the flow from solar to loads and the generator; solar kWh today per controller, with a 15-minute chart; the generator's status and today's run time, starts and kWh; recent events.
  - **Widgets:** small and medium home-screen widgets, and circular, rectangular and inline lock-screen widgets.
  - **Data:** the app polls `/api/live` every 5 s while on screen and `/api/energy?days=1` every minute, and stops in the background. Widgets fetch `/api/live` about every 15 minutes. The server gzips HTTP answers over 1 KB, which cuts `/api/live` from about 31 KB to 4.5 KB, so an hour of the app open costs about 3 MB of the VM's free egress.
  - **Signing:** it is signed with a free Apple ID, so it has to be run from Xcode again every 7 days.
- Left for deployment: an hour-long internet-outage test (the "done when" check), and cabling the Pi to the shop mesh node (its address changes, so the MATE3s needs the new one and another reboot). Nightly backups sit on the VM's own disk, so copies should go somewhere else too.

**Decided (2026-12-12): the cloud provider is Google Cloud's always-free e2-micro.** The other options were Hetzner at about $4–5/month, the cheapest paid option in most comparisons, and Oracle's always-free Arm tier, which was halved in 2026 and reclaims idle VMs.

**Still to decide:** powering the Pi from the wall or the battery bank; whether to build the local fallback page.

### 11.2 Milestone 7 plan: weather and solar performance

**Goal.** Answer "did the panels do as well as they should have today?", and explain the days they didn't. Catch dirt, snow, shading, a failing panel, string or connection early, instead of noticing a slow drop in harvest months later.

**Data sources (all read-only):**
- **Modeled sunlight (free, no account):** Open-Meteo's hourly/15-minute shortwave radiation (global, direct and diffuse) and cloud cover for the site's latitude/longitude. Good at clear vs. cloudy; blind to local haze or a single passing cloud.
- **The Davis Vantage Pro2 via the WeatherLink v2 cloud API:** outdoor temperature, humidity, wind, rain and barometer now; **solar radiation once a Davis Solar Radiation Sensor (#6450, on the #6673 sensor shelf) is added**, at which point measured sunlight replaces the model automatically. An API key v2 and secret are generated at weatherlink.com and put in `config.toml` (`[weatherlink] api_key`, `api_secret`) by the owner; never committed, never pasted in chat. Update rate and history access depend on the WeatherLink subscription; 15-minute data is enough for this.
- **The two Davis AirLink sensors on the LAN** (local API, `GET /v1/current_conditions`): outdoor temperature/humidity and PM2.5. Wildfire smoke cuts solar output noticeably; logging PM2.5 explains "hazy" low days.

**How performance is judged.** The two arrays have different orientations and sizes, so they are never compared raw:
1. **Physical model (when the array details are configured):** `[arrays.2]` / `[arrays.3]` with tilt, azimuth and rated kW (STC). Sunlight (modeled or measured, which is on a level surface) is converted to the sunlight on each array's tilted plane with standard solar geometry (sun position, a transposition model such as Perez or Hay-Davies), then to expected DC power with a temperature correction from outdoor temperature. Result per array: expected vs. actual power and a daily **performance ratio** (actual kWh ÷ expected kWh). Accurate from day one.
2. **Learned baselines (always, no setup):** each array is compared with its own history: its normal output for that sunlight level, time of day and time of year, learned from clear-sky days. Shop vs. Post is compared through their **ratio**, against the ratio usually seen at that time of day and season (it varies naturally because they face different ways); a step change flags one array. Needs a few weeks of history; doubles as a cross-check on the physical model.

Underperformance (e.g. ratio below its normal band on a clear day, or one array drifting against the other over several days) becomes an event and is shown on the Energy screen.

**Storage:** `weather_readings` (per source, every few minutes; partitioned like the other detail tables) and `weather_1min`/`weather_daily` rollups; `array_performance_daily` (expected kWh, actual kWh, ratio, method used, clear-sky flag) per array per day.

**Screens:**
- History: sunlight (W/m²) overlaid on the solar chart, an expected-vs-actual line per array, outdoor temperature, PM2.5.
- Energy: a daily performance-ratio chart per array and a "Shop vs. Post" ratio chart, with flagged days.
- Live: outdoor temperature and conditions on the dashboard; a cold-charging warning for the LiFePO4 bank when it is below freezing outside (no real battery temperature sensor is fitted).

**Where it runs:** after milestone 6, the Pi polls the AirLinks (local) and the cloud server fetches Open-Meteo and WeatherLink; before that, the Mac does all three.

**Needed from the owner:** each array's tilt, azimuth and rated size (optional but recommended); the WeatherLink API key and secret in config; the site's latitude/longitude (set 2026-11-30); optionally, the Davis solar sensor.

**Build order:** 1. Open-Meteo modeled sunlight; 2. WeatherLink, which also carries the AirLinks (so no local AirLink polling, and nothing extra for the Pi); 3. performance calculations and their screens; 4. underperformance events.

**As built so far (step 1, 2026-11-30):**
- `weather.py`: `WeatherJob` runs inside `solarmon run` when `[site] latitude`/`longitude` are set (and `[weather] open_meteo` isn't false). Every 15 minutes it fetches Open-Meteo's 15-minute sunlight (global, direct, diffuse), air temperature and hourly cloud cover; the first fetch reaches back to the start of history (up to 92 days), later ones refresh the last two days, since the model revises recent values. Retries after 5 minutes on failure; the location (rounded to 0.01°) is the only thing sent.
- Open-Meteo labels each 15-minute value with the end of the interval it averages; SolarMon stores it under the interval's start. Only finished intervals are kept. The model sometimes reports diffuse light above the total at the top of the hour; diffuse is clamped to the total.
- Migration 004: `weather_model` (one row per 15 minutes, kept indefinitely, not partitioned) and the `weather_daily` view (kWh/m² = peak sun hours, daylight cloud cover, air temperature range).
- History: a "Sunlight on a level surface" chart under Solar, with the modeled air temperature in its legend. Energy: sunlight per day, solar output per peak sun hour for each array (shown once a day has at least 0.2 sun hours), sunlight in the totals and the daily table. System: a Weather card.
- Fixed on the way: a day's solar kWh comes from the controllers' own counters, which reset at midnight by their clocks. When that reset landed a minute after ours, the first minute still held yesterday's total and inflated the day (Nov 30 showed 4.7 kWh before sunrise). The daily figure now counts only from the reset.
- First look: on cloudy days (Nov 27–29, 81–92% daylight cloud) output per sun hour ranged 5.1–8.4 kWh, so the model's sunlight is only a rough guide under heavy cloud. That's expected; measured sunlight (the Davis sensor) or the learned baselines will tighten it.


**As built so far (step 2, 2026-11-30):**
- The account holds two stations. "Mountain House" (114122; WeatherLink Live, Vantage Pro2, outdoor and indoor AirLinks, Pro plan, 5-minute archive) is 5.3 km from `[site]` and is the one used. "Upper CV" (10647; WeatherLinkIP, 167 km away, Basic plan) lists a solar sensor that reports nothing and has no access to past data. Mountain House has no solar sensor, so sunlight is still modeled.
- `weatherlink.py`: `WeatherLinkJob` runs when `[weatherlink] api_key` and `api_secret` are set. It uses `[weatherlink] station_id` or the station nearest `[site]`, and every 15 minutes requests `/historic` records from an hour before the newest one it has (in the API's 24-hour windows), so outages and restarts leave no gap. The first run reaches back to the start of SolarMon's history (Nov 27: 1,150 records in four requests). Errors never include the request URL, which carries the key. Every minute it also fetches `/current` (the station's current conditions, which the WeatherLink Live uploads about once a minute) and keeps the newest reading in memory for the Live page's weather strip; it is never stored, and a failure is reported on the System tab's WeatherLink card without touching the archive fetch (added 2026-12-03).
- Records are labeled with the end of their interval and stored under the start, converted to metric (°C, m/s, mm, hPa). The console's barometer is folded into the station's row; the indoor AirLink and the console's inside temperature are ignored.
- Migration 005: `weather_station` (one row per record, `sensor` = 'iss' every 5 minutes or 'airlink' every 15) and the `weather_station_daily` view (temperature range, rain, gusts, measured sunlight and how much of the day it covers, PM2.5).
- History: an "Outside" chart (station temperature against the model, with humidity and wind in its legend) and a PM2.5 chart. The sunlight chart adds a measured line once the station reports sunlight. Energy: a day's sun hours come from the station when its sensor covered at least 90% of the day, otherwise from the model; the daily table gains a Weather column (°F range, rain, gusts, PM2.5). System: a WeatherLink card.
- First look: station and model temperatures agreed within about 1.5 °C overnight on Nov 29–30. The 0.49 in of rain on Nov 29 and 0.58 in by 10 a.m. on Nov 30 match the low solar on those days.

**As built so far (step 3, 2026-11-30), without array details:**
- `solar.py`: sun position (NOAA equations) and clear-sky sunlight on a level surface (Haurwitz). Checked: solar noon 11:50 local in late November at the site, about 2.9 kWh/m² on a clear late-November day and 8.8 at midsummer.
- `performance.py`, run by the rollup job (the last 3 days every 15 minutes, every day hourly, because weather data arrives late; also `solarmon db rollup`). Per day: sunlight (measured when the station covered 90% of the day, otherwise modeled) against a cloudless sky gives `clearness`; a day is clear at ≥ 0.75 with modeled cloud ≤ 30%.
- **Battery-full days are excluded.** Off-grid, the charge controllers throttle the panels once the battery is charged. A day with more than 10% of daylight (modeled sun ≥ 100 W/m²) in Absorb, Float or Equalize is shown but never judged or used for a baseline. Nov 29 was the first such day (10–11%, after a generator run).
- Each array's yield (kWh per kWh/m²) on clear, complete, unthrottled days sets its baseline: the median of the last 45 days, once there are 3. Expected kWh = baseline × the day's sunlight; performance = actual ÷ expected. The Shop/Post ratio is judged the same way against its usual clear-day value; both arrays see the same weather, so a lasting shift points at one array. Only clear days are reliable judgements.
- Migration 006: `solar_conditions_daily` and `array_performance_daily`.
- Energy: an "Array performance on clear days" card (says what it is still learning until there are baselines), a Shop-vs-Post ratio chart with its usual value, and a Performance column in the daily table (clear or cloudy, % of a clear sky, battery-full share, each array's score).
- First look: no clear days yet (Nov 27–30 were 11–84% of a clear sky with 81–100% cloud), so both arrays are learning. Shop has made 0.41–0.56 of Post's output. Nov 27 made 15.8 kWh at a modeled 64% of a clear sky, more than Nov 28 at 84%: under broken cloud the model is rough, which is why only clear days are judged. A Davis solar sensor would make cloudy days usable too.

**As built (step 4, 2026-11-30): underperformance events.** The performance pass raises events for finished days in the last week, once per array, day and kind, timestamped at the end of the day they describe. They're written straight to `events`, appear in the Events tab, and have their own "Solar performance" filter on the Events screen:
- `array_underperforming` (warning): a judged (clear, unthrottled) day below 85% of the array's normal, e.g. "Post Panels made 6.0 kWh on a clear Mon 16 Nov, 80% of normal (about 7.5 kWh expected from its recent clear days)".
- `array_ratio_shift` (warning): on an array's last 2 judged days, its share against the other array was more than 15% below usual. Only the lagging array gets the event (the other's share rises with it).
- `array_normal` (info): a judged day at 95% or better after one of those warnings.
- Recomputing old days (the hourly pass) never repeats an event or raises events about days more than a week old.

**Still open in M7:** the physical model, once each array's tilt, direction and rated kW are in config (or fitted from clear-day power curves); comparing the Shop/Post ratio by time of day as well as per day.

---

## 12. Open questions for you

1. ~~**UI form factor**~~ — decided: browser dashboard (§6.1).
2. ~~**FLEXnet DC shunts**~~: decided. A = battery current; B and C unused.
3. ~~**AC source**~~: decided. Off-grid, generator only.
4. ~~**Battery temperature**~~: decided. No real sensor; temperature is hidden.
5. ~~**Battery bank**~~: decided. 440 Ah LiFePO4.
6. ~~**Retention**~~: decided. 30 days of 1-second detail, then 1-minute history indefinitely.
7. ~~**Access**~~: decided. This Mac only for now; mobile access in a later iteration. (Since M6, 2026-12-12: any device on the tailnet, from anywhere.)
8. **Other docs:** you mentioned adding further decoding docs. Are there any beyond the MATE3 data-logging app note? (The `obpre`/`Open` messages turned out to be MATE3s debug text; see §3.2.)
9. ~~**Charge controller names**~~: decided. Port 02 "Shop Panels", port 03 "Post Panels".
