# Setting up the Raspberry Pi collector

The Pi sits at home next to the MATE3s, receives its UDP stream (and reads Modbus), keeps
everything in an on-disk queue and forwards it to the SolarMon server. If the internet or
the server is down, it keeps buffering and catches up afterwards; nothing is lost.

## 1. Hardware and OS

1. Raspberry Pi 5 (2 GB is plenty) with its 27 W+ USB-C supply, active cooler and case.
2. On the Mac, use **Raspberry Pi Imager** to write **Raspberry Pi OS Lite (64-bit)** to
   the microSD card. In the Imager's settings: hostname `solarmon-pi`, your username,
   enable SSH with your public key. Leave Wi-Fi unset: the Pi uses Ethernet.
3. Plug the Pi into the mesh node in the shop (the same node the MATE3s should use) and
   power it on. In the router/mesh app, reserve a fixed address for it.

## 2. Software

```bash
ssh solarmon-pi
sudo apt update && sudo apt install -y python3-venv git
git clone https://github.com/stephen-scheiman/SolarMon.git ~/solarmon
python3 -m venv ~/.venvs/solarmon
~/.venvs/solarmon/bin/pip install -e ~/solarmon
```

(The collector doesn't need PostgreSQL; only the server does.)

## 3. Tailscale

Install Tailscale on the Pi, the server and your Mac/phone, and sign in to the same
account (https://tailscale.com/download/linux on the Pi:
`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`).
The server's Tailscale name (e.g. `solarmon-cloud`) is what the Pi sends to.

## 4. Configure

On the server, generate a token and add it to the server's config.toml:

```bash
solarmon token
```

```toml
[udp]
enabled = false
[ingest]
tokens = { pi = "the-token" }
```

On the Pi, create `~/.local/share/solarmon/config.toml`:

```toml
[edge]
server_url = "http://solarmon-cloud:8080"
token = "the-token"
name = "pi"

[modbus]
enabled = true
host = "192.168.68.101"
```

Try it in the foreground first:

```bash
~/.venvs/solarmon/bin/solarmon edge
```

## 5. Run it as a service

```bash
~/.venvs/solarmon/bin/solarmon service install --role edge
sudo loginctl enable-linger $USER     # start at boot without anyone logging in
~/.venvs/solarmon/bin/solarmon service status
```

Logs: `~/.local/share/solarmon/logs/solarmon.log` (`solarmon service logs`). The
queue is `~/.local/share/solarmon/edge/queue.db`.

## 6. Switch the MATE3s over

On the MATE3s, change the data stream's destination address from the Mac to the Pi's
fixed address (port 57027). The server's **System** tab shows the collector as
"Connected", and the dashboard is live a couple of seconds behind real time.
Then the Mac's own service can be removed with `solarmon service uninstall`.
