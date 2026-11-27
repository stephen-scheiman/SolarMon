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
| **DB Writer** | Buffers readings and writes in batches (every 5 s or 500 rows) using `COPY`. If Postgres is unavailable it spools to a local file and replays it when the database is back, so data isn't lost. |
| **Live API** | FastAPI app. `/ws/live` pushes the latest state about once a second; REST endpoints serve history, rollups, events and system info to the UI. Serves the static frontend. |
| **Rollup job** | Every minute, aggregates to 1-minute rows; nightly, writes the daily summary row. Runs as an asyncio task in the same process. |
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

### 5.2 Schema (initial)

```sql
-- Every datagram exactly as received, for audit and re-decoding
raw_packets (
  id            bigserial PRIMARY KEY,
  received_at   timestamptz NOT NULL,
  source_ip     inet,
  payload       text NOT NULL,
  status        text NOT NULL  -- 'decoded' | 'ignored' | 'error'
  error         text
)

devices (
  port          smallint PRIMARY KEY,
  device_type   smallint NOT NULL,
  model         text NOT NULL,        -- 'Radian inverter', 'FLEXmax charge controller', ...
  name          text,                 -- user label, e.g. 'Main inverter'
  first_seen    timestamptz,
  last_seen     timestamptz
)

inverter_readings (
  ts                      timestamptz NOT NULL,
  port                    smallint NOT NULL REFERENCES devices,
  l1_inverter_current_a   smallint,  l1_charger_current_a smallint,
  l1_buy_current_a        smallint,  l1_sell_current_a    smallint,
  l1_grid_input_v         smallint,  l1_gen_input_v       smallint,
  l1_output_v             smallint,
  l2_...                                                  -- same set for L2
  operating_mode          text,      operating_mode_code  smallint,
  ac_mode                 text,      ac_mode_code         smallint,
  active_ac_input         text,      -- 'Grid (AC1)' | 'Generator (AC2)'
  battery_voltage_v       numeric(4,1),
  errors                  text[],    error_code           smallint,
  warnings                text[],    warning_code         smallint,
  aux_output_on           boolean,   relay_output_on      boolean,
  nominal_vac             smallint,  -- 120 | 230
  misc_code               smallint,
  -- derived
  l1_output_power_w       integer,   l2_output_power_w    integer,
  PRIMARY KEY (port, ts)
)

charge_controller_readings (
  ts, port,
  pv_voltage_v            smallint,
  pv_current_a            smallint,
  pv_power_w              integer,        -- derived
  charge_current_a        numeric(4,1),   -- whole + tenths
  charge_power_w          integer,        -- derived
  battery_voltage_v       numeric(4,1),
  charger_mode            text,  charger_mode_code smallint,
  aux_mode                text,  aux_active boolean, aux_mode_code smallint,
  errors                  text[], error_code smallint,
  daily_energy_kwh        numeric(4,1),
  daily_amp_hours         smallint,       -- NULL when device reports 9999
  PRIMARY KEY (port, ts)
)

battery_monitor_readings (
  ts, port,
  battery_voltage_v       numeric(4,1),
  state_of_charge_pct     smallint,
  shunt_a_current_a       numeric(5,1),   -- signed
  shunt_b_current_a       numeric(5,1),
  shunt_c_current_a       numeric(5,1),
  shunt_a_enabled boolean, shunt_b_enabled boolean, shunt_c_enabled boolean,
  battery_temp_c          smallint,       -- NULL when no RTS (99)
  charge_params_met       boolean,
  relay_auto              boolean,
  relay_closed            boolean,
  status_code             smallint,
  PRIMARY KEY (port, ts)
)

-- FNDC slow values, one row per (day, metric), updated when a new value arrives
battery_monitor_daily (
  day date, port smallint,
  metric       text,          -- 'Today''s net input Ah', 'Days since full', ...
  value        numeric(8,2),
  unit         text,          -- 'Ah' | 'kWh' | 'days' | '%'
  updated_at   timestamptz,
  PRIMARY KEY (day, port, metric)
)

-- State changes, so "when did the generator start?" is a simple query
events (
  id bigserial PRIMARY KEY,
  ts timestamptz NOT NULL,
  port smallint,
  kind text,          -- 'mode_change' | 'error_set' | 'error_cleared' | 'warning_set' | 'aux' | 'device_offline' | ...
  description text,   -- 'Charger mode Bulk → Absorb'
  severity text       -- 'info' | 'warning' | 'error'
)

-- 1-minute rollups (avg/min/max of key metrics) and a daily summary
readings_1min (...),  daily_summary (...)
```

Code-to-label tables (`ref_inverter_modes`, `ref_cc_charger_modes`, ...) are also created in the database from the same Python constants, so the DB is self-describing.

### 5.3 Volume and retention
- About 3 device rows per second, roughly 260k rows/day, about 30–40 MB/day including indexes.
- Reading tables are **range-partitioned by month** on `ts`, with BRIN indexes on `ts`.
- Retention (configurable, **decided 2026-11-27**): **full 1-second data for 30 days**, 1-minute rollups and daily summaries kept indefinitely, raw packets 30 days. Dropping an old month is just dropping its partition.

### 5.4 The app's own Postgres instance
- A **dedicated cluster** created with `initdb` from Homebrew `postgresql@18`, separate from the existing `brew services` server on 5432.
- **Data directory:** `~/Library/Application Support/SolarMon/pgdata`. It must **not** be inside iCloud Drive: iCloud syncing a live Postgres data directory will corrupt it. (The repo itself lives at `~/Code/solarmon`, also outside iCloud.)
- **Port 5433**, listening on `localhost` only, Unix-socket peer/trust authentication for the local user.
- Managed by the CLI: `solarmon db init | start | stop | status | migrate | backup`.
- Started at login by its own launchd agent (`com.solarmon.postgres`).
- Schema migrations are numbered SQL files (`migrations/001_init.sql`, …) applied by a small runner that tracks versions in `schema_migrations`.
- Nightly `pg_dump` to a configurable backup folder (iCloud Drive is fine for dumps).

---

## 6. User interface

### 6.1 Approach
**Decided (2026-11-27): browser-based dashboard**, served by the app at `http://localhost:8080`, on this Mac only for now. Access from phones and tablets on the home network is deferred to a later iteration.

Why the browser rather than a native Python GUI: animated SVG power-flow diagrams, smooth charts and responsive layouts are much easier to make polished in the browser. It also needs no packaging, works from any device in the house, and the Python side stays pure backend. The frontend is a small static app (HTML, CSS, a little JavaScript) with no build step to start with. Charts use a single library (uPlot or ECharts).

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
- Battery: SOC ring gauge colored by level, with voltage, signed current (charging or discharging) and temperature.
- Mode badges use consistent colors (e.g. Bulk amber, Absorb orange, Float green, Silent grey; Inverter On blue, Error red).
- Any active error or warning turns its node's border red or amber and shows the decoded text on the card.
- Sparklines on each card show the last 15 minutes.
- A connection indicator shows packet age; the screen visibly goes "stale" if packets stop.

**2. History**
- Time-range picker (1 h, 24 h, 7 d, 30 d, custom).
- Stacked synchronized charts: PV power and charge power; battery SOC and voltage; inverter load per leg; battery current.
- The mode timeline sits as a colored band under the charts, so you can see when the controller went Bulk → Absorb → Float.

**3. Energy**
- Daily bars: PV harvest (CC daily kWh), battery net in/out (FNDC), load energy (integrated).
- Calendar heat-map of daily harvest.

**4. Events**
- Filterable log of mode changes, errors and warnings, with decoded descriptions and durations.

**5. System**
- Discovered devices (port, model, label you can edit, last seen), packet rate, decode-error count, DB size, retention, last backup.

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
├── migrations/001_init.sql ...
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
│   ├── db/
│   │   ├── instance.py      # initdb / pg_ctl management
│   │   ├── migrate.py
│   │   └── writer.py        # batched COPY + spool on failure
│   ├── rollup.py
│   ├── web/
│   │   ├── app.py           # FastAPI: REST + WebSocket
│   │   └── static/          # dashboard frontend
│   └── replay.py
└── tests/
    ├── fixtures/            # live captures + the prototype's August log
    └── test_decoder_*.py, test_hub.py, test_writer.py
```

The early prototype (`main.py`, `datapipe.py`, `sql_stuff`, `solar_log.txt`) was removed after M1; it remains in git history (commit `40d1886`). Its August log is kept as a test fixture.

---

## 8. Technology choices

| Concern | Choice | Reason |
|---|---|---|
| Python | 3.13 (3.14 if all dependencies support it) | Current; asyncio-native |
| Env and packaging | `pyproject.toml` + a plain venv at `~/.venvs/solarmon` (editable install) | No extra tooling; venv kept outside the repo |
| Web/API | FastAPI + Uvicorn | Async, WebSocket support, minimal |
| DB driver | psycopg 3 (async, `COPY` support) | Maintained, fast bulk insert |
| Database | PostgreSQL 18 (Homebrew, already installed) | Dedicated cluster per §5.4 |
| Config | TOML file at `~/Library/Application Support/SolarMon/config.toml` | |
| Frontend | Static HTML/CSS/JS, uPlot or ECharts, SVG for the diagram | No Node toolchain needed |
| Tests | pytest, hypothesis for decoder fuzzing | |
| Service | launchd agents for `solarmon run` and the Postgres cluster | Starts at login, restarts on crash |

---

## 9. Reliability and error handling

| Situation | Behavior |
|---|---|
| Malformed or unknown record | Logged, kept in `raw_packets` with status `error`; the rest of the datagram is still decoded |
| Out-of-range value (e.g. SOC > 100) | Stored as NULL with a decode warning |
| Postgres down | Writer spools to a local JSONL file and replays it on reconnect; the live UI keeps working |
| No packets for 10 s | Hub marks devices stale, UI shows "No data", an event is recorded |
| Device disappears from the stream | `device_offline` event; it reappears automatically |
| App restart | Ingestion resumes; gaps are visible in charts rather than interpolated |
| MATE3s IP changes | Irrelevant: we listen on all interfaces; source IP is recorded |

Logging uses Python `logging` to rotating files in `~/Library/Logs/SolarMon/`. The prototype's text log is replaced by the `raw_packets` table.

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
| M2 | **Own Postgres + storage** | `solarmon db init` creates the cluster; migrations run; live data lands in readable tables; spool-on-failure works |
| M3 | **Live dashboard** | Power-flow screen updates every second from the WebSocket, with stale detection |
| M4 | **History, energy, events** | Charts, mode timeline, daily energy, event log; rollups and retention running |
| M5 | **Run as a service** | launchd agents, nightly backups, System screen; survives reboot |
| Later | Mobile access (phones/tablets on the home network, with access hardening); alerts (low SOC, errors, generator start) as macOS notifications or push; CSV export |

---

## 12. Open questions for you

1. ~~**UI form factor**~~ — decided: browser dashboard (§6.1).
2. ~~**FLEXnet DC shunts**~~: decided. A = battery current; B and C unused.
3. ~~**AC source**~~: decided. Off-grid, generator only.
4. ~~**Battery temperature**~~: decided. No real sensor; temperature is hidden.
5. ~~**Battery bank**~~: decided. 440 Ah LiFePO4.
6. ~~**Retention**~~: decided. 30 days of 1-second detail, then 1-minute history indefinitely.
7. ~~**Access**~~: decided. This Mac only for now; mobile access in a later iteration.
8. **Other docs:** you mentioned adding further decoding docs. Are there any beyond the MATE3 data-logging app note? (The `obpre`/`Open` messages turned out to be MATE3s debug text; see §3.2.)
9. ~~**Charge controller names**~~: decided. Port 02 "Shop Panels", port 03 "Post Panels".
