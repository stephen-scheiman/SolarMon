# Setting up the cloud server

SolarMon's server (database, rollups, backups and the dashboard) runs on a small Google
Cloud VM. The Raspberry Pi at home sends it everything over Tailscale; see
[RASPBERRY_PI.md](RASPBERRY_PI.md) for the Pi. This is how `solarmon-vm` was set up on
2026-12-12, in the order that works.

## What it costs

Google Cloud's free tier includes one **e2-micro** VM (2 shared vCPUs, 1 GB memory) in
`us-west1` (Oregon), `us-central1` or `us-east1`, a **30 GB standard disk**, and **1 GB a
month of outbound traffic**. It has no end date, but Google can change it with 30 days'
notice. A billing account (a card) is required, and anything beyond the free tier is
charged, so add a **$1 budget alert** (Billing → Budgets & alerts).

SolarMon fits:
- **Disk:** the database levels off at a few GB with 30 days of 1-second detail. Nightly
  backups are about 60 MB each, 14 kept.
- **Traffic:** data the Pi sends up is inbound and free. The live page is about 38 MB an
  hour before compression, and the browser and server compress it to about 1–2 MB an
  hour, so the free 1 GB covers several hundred hours of watching.
- **Memory:** tight for PostgreSQL plus the server, so the VM gets a 2 GB swap file.

## 1. gcloud on the Mac

```bash
brew install --cask gcloud-cli
gcloud auth login                      # opens the browser; sign in to the account that owns the project
gcloud config set project solarmon-517601
gcloud services enable compute.googleapis.com
```

## 2. Create the VM

```bash
gcloud compute instances create solarmon-vm --zone=us-west1-b --machine-type=e2-micro \
  --image-family=debian-13 --image-project=debian-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-standard
```

Debian 13 matches the Pi. The disk grows to 30 GB on its own at first boot. Until Tailscale
is up, log in with `gcloud compute ssh solarmon-vm --zone=us-west1-b`.

## 3. Pacific time, swap and PostgreSQL 18

**Set the time zone first.** SolarMon splits days (database partitions, daily totals,
the backup time) at local midnight, by the machine's own clock. Google's images run on
UTC, and a UTC server can't take history made on Pacific time: the database refuses
new days because they overlap existing ones.

```bash
sudo timedatectl set-timezone America/Los_Angeles

sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo "/swapfile none swap sw 0 0" | sudo tee -a /etc/fstab
echo "vm.swappiness=10" | sudo tee /etc/sysctl.d/99-swappiness.conf && sudo sysctl -p /etc/sysctl.d/99-swappiness.conf

sudo apt-get update && sudo apt-get install -y postgresql-common git python3-venv
# SolarMon runs its own database cluster, so stop the package from making one
sudo sed -i "s/^#\?\s*create_main_cluster.*/create_main_cluster = false/" /etc/postgresql-common/createcluster.conf
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
sudo apt-get install -y postgresql-18
```

PostgreSQL 18 comes from the PostgreSQL project's own packages (Debian 13 ships 17), to
match the Mac: a dump from a newer server doesn't load into an older one.

## 4. SolarMon

```bash
git clone https://github.com/stephen-scheiman/SolarMon.git ~/solarmon
python3 -m venv ~/.venvs/solarmon
~/.venvs/solarmon/bin/pip install -e ~/solarmon
```

The config lives at `~/.local/share/solarmon/config.toml` (`chmod 600`). It is the Mac's
config copied across unread, so the WeatherLink keys and the Pi's token never appear on
screen, with these differences:

```toml
[udp]
enabled = false          # the Pi receives the stream
[modbus]
enabled = false          # the Pi polls Modbus
[system]
keep_awake = false       # macOS only
[web]
bind = "0.0.0.0"         # reachable over Tailscale; Google's firewall keeps 8080 off the internet
[ingest]
tokens = { pi = "the-token" }
```

Then create the database and the services:

```bash
~/.venvs/solarmon/bin/solarmon db init
sudo loginctl enable-linger $USER      # start at boot without anyone logging in
~/.venvs/solarmon/bin/solarmon service install --role server
```

After copying files onto the VM by hand, run `sync` before any reboot or reset: a hard
reset can leave a just-written file empty. (Found while testing this setup; SolarMon's
own files, its service units, the database settings and the spool, are flushed to disk
since commit 316b483.)

## 5. Tailscale and the firewall

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --hostname=solarmon-vm      # open the printed link and approve it
```

Then, from the Mac:

```bash
gcloud compute instances add-tags solarmon-vm --zone=us-west1-b --tags=tailscale
gcloud compute firewall-rules create allow-tailscale-udp --network=default --direction=INGRESS \
  --action=ALLOW --rules=udp:41641 --source-ranges=0.0.0.0/0 --target-tags=tailscale
gcloud compute firewall-rules create allow-ssh-from-google-browser --network=default --direction=INGRESS \
  --action=ALLOW --rules=tcp:22 --source-ranges=35.235.240.0/20
gcloud compute firewall-rules delete default-allow-ssh default-allow-rdp
```

- UDP 41641 lets the Pi and the Mac connect to the VM directly (about 41 ms) instead of
  through a Tailscale relay (72 ms via Seattle).
- SSH is closed to the internet. It is allowed only from Google's range, so the **SSH**
  button in the Cloud console still works. The serial console is the last resort.
- Nothing else is reachable from the internet: the dashboard and ingest answer only on
  the tailnet.

On the Mac, `~/.ssh/config` has:

```
Host solarmon-vm
    HostName solarmon-vm
    User stephen
    IdentityFile ~/.ssh/google_compute_engine
    IdentitiesOnly yes
    UserKnownHostsFile ~/.ssh/google_compute_known_hosts
```

so `ssh solarmon-vm` works over Tailscale. (`gcloud compute ssh` no longer does, since
it goes through the public address.)

## 6. Move the history and switch the Pi

1. Stop the Mac's SolarMon server but not its database:
   `launchctl bootout gui/$(id -u)/local.solarmon`. The Pi can't send, so it holds
   everything in its queue.
2. On the Mac, dump the database:
   ```bash
   pg_dump -h "$HOME/Library/Application Support/SolarMon/run" -p 5433 -d solarmon -Fc -Z 6 -f solarmon.dump
   ```
   (58 MB for 15 days, in 9 s.)
3. Copy it up (`scp solarmon.dump solarmon-vm:/tmp/`) and load it on the VM:
   ```bash
   B=/usr/lib/postgresql/18/bin; H=~/.local/share/solarmon/run
   systemctl --user stop solarmon
   $B/dropdb -h $H -p 5433 solarmon
   $B/createdb -h $H -p 5433 -E UTF8 -T template0 solarmon
   $B/pg_restore -h $H -p 5433 -d solarmon --no-owner --exit-on-error /tmp/solarmon.dump
   $B/psql -h $H -p 5433 -d solarmon -c analyze
   systemctl --user start solarmon
   ```
   (About 5 minutes on the e2-micro.) Compare row counts with the Mac before going on.
4. Point the Pi at the VM: in the Pi's config.toml,
   `server_url = "http://solarmon-vm:8080"`, then `systemctl --user restart solarmon-edge`.
   It sends what it held within seconds.
5. Remove the Mac's service: `solarmon service uninstall`. Its data stays in
   `~/Library/Application Support/SolarMon`.

On 2026-12-12 the move lost nothing: no gap in the stream longer than 5 s, and every
daily total and generator run matched the Mac's.

## Day to day

- Dashboard: `http://solarmon-vm:8080` on any device signed in to Tailscale.
- Log in: `ssh solarmon-vm`.
- Update: `cd ~/solarmon && git pull && ~/.venvs/solarmon/bin/solarmon service restart`.
- Status and logs: `solarmon service status`, `solarmon service logs`, or
  `~/.local/share/solarmon/logs/solarmon.log`.
- The nightly backups are on the VM's own disk, so they don't survive losing the VM.
  Copy one to the Mac now and then (`scp 'solarmon-vm:.local/share/solarmon/backups/*' …`).

## Going back to the Mac

`solarmon service install` on the Mac, and set the Pi's `server_url` back to
`http://Stephens-MacBook-Air.local:8080` (the Pi keeps a copy of that config in
`config.toml.bak-before-vm`). The Mac's database stops at 18:09 on 2026-12-12, so move
the history back the same way first.
