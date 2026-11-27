# SolarMon

Monitors an OutBack solar system through the MATE3s UDP data stream. See [docs/DESIGN.md](docs/DESIGN.md).

**Status:** milestone 1 (decoder and capture). Database storage is M2; the browser dashboard is M3.

## Setup

Keep the virtualenv outside the repo:

```bash
cd ~/Code/solarmon && python3 -m venv ~/.venvs/solarmon && ~/.venvs/solarmon/bin/pip install -e ".[dev]"
```

## Use

```bash
solarmon run --no-db                 # live panel; raw datagrams saved to ~/Library/Application Support/SolarMon/raw/
solarmon run --no-db --format lines  # one line per packet, plus events
solarmon run --no-db --format json   # full decoded packets as JSON lines
solarmon replay FILE [--speed 10]    # replay a .jsonl capture (or the old solar_log.txt); --speed 0 = instant
solarmon replay FILE --udp 127.0.0.1:57028   # send a capture over UDP to `solarmon run --port 57028`
solarmon decode FILE --strict        # decode a capture to JSON lines; exit 1 on any decode error
solarmon info                        # show paths and settings
```

The MATE3s must be set to send its data stream to this Mac on UDP port 57027. Only one program can listen on that port, so stop the old `main.py` / `datapipe.py` first.

Settings: `~/Library/Application Support/SolarMon/config.toml` (`[udp] bind`, `[udp] port`, `stale_after_s`), or the environment variables `SOLARMON_HOME` and `SOLARMON_UDP_PORT`.

## Tests

```bash
~/.venvs/solarmon/bin/pytest
```
