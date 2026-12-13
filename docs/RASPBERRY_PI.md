# Setting up the Raspberry Pi collector

The Pi sits at home next to the MATE3s, receives its UDP stream (and reads Modbus), keeps
everything in an on-disk queue and forwards it to the SolarMon server. If the internet or
the server is down, it keeps buffering and catches up afterwards; nothing is lost.

## 1. Hardware and OS

1. Raspberry Pi 5 (2 GB is plenty) with its 27 W+ USB-C supply, active cooler and case.
2. On the Mac, use **Raspberry Pi Imager** to write **Raspberry Pi OS Lite (64-bit)** to
   the microSD card. In the Imager's settings: hostname `solarmon-pi`, your username,
   enable SSH with your public key. Leave Wi-Fi unset: the Pi uses Ethernet.
   (The desktop image works too: it already has git, Python and venv, so step 2 needs no
   `apt` and no sudo.)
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
`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up --hostname=solarmon-pi`,
then open the link it prints and approve the Pi).
The server's Tailscale name (`solarmon-vm`; see [CLOUD_VM.md](CLOUD_VM.md)) is what the Pi sends to.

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
server_url = "http://solarmon-vm:8080"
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
fixed address (port 57027). **Then reboot the MATE3s**: it keeps sending to the old
address until it restarts, even if the stream is turned off and on. The server's
**System** tab shows the collector as "Connected", and the dashboard is live a couple of
seconds behind real time.

Only one machine should poll Modbus. Turn it off on the Mac (`[modbus] enabled = false`)
and on in the Pi's config, then restart both. Turn the Mac's receiver off too
(`[udp] enabled = false`).

Once the cloud server has the history, the Mac's own service can be removed with
`solarmon service uninstall` (done 2026-12-12).

## Using the Mac as the server instead

The Pi can also send to the Mac's SolarMon over the home network. That is how it ran on
2026-12-12 until the cloud server took over, and it is the way back if the VM is ever
gone. In the Mac's config.toml:

```toml
[web]
bind = "0.0.0.0"        # the dashboard and ingest answer on the home network, not just the Mac
[ingest]
tokens = { pi = "the-token" }
```

and in the Pi's config, `server_url = "http://<Mac name>.local:8080"` (the `.local` name
keeps working if the Mac's address changes). Tailscale isn't needed for this. Switching
between the Mac and the VM changes only `server_url`.
