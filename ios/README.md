# SolarMon for iPhone

A SwiftUI app and home-screen and lock-screen widgets that show the most important parts of
the system at a glance. It reads the same `/api/live` and `/api/energy` answers as the web
dashboard, from the cloud VM over Tailscale.

- **Alerts** at the top when something needs a look: no data from the MATE3s, inverter or
  charge controller errors, a controller offline, battery under 40 % (red under 20 %), battery
  voltage critical or over, a generator start that's waiting for AC.
- **Battery**: SOC ring, charging or discharging watts, time to full or empty, voltage band,
  and the flow from solar to loads (and the generator when it runs).
- **Solar**: kWh today, live watts, each controller's kWh, mode and peak, and the last 15
  minutes as a chart.
- **Generator**: status, how it started, and today's run time, starts and kWh.
- **Recent events** from the server's event log.

The app polls every 5 seconds while it's on screen and stops in the background. Widgets
refresh about every 15 minutes, as iOS allows. The server gzips its answers, so this costs
little of the VM's 1 GB a month of free egress.

## Build and run

1. Install Xcode from the Mac App Store, open it once to finish setup, then:
   `sudo xcode-select -s /Applications/Xcode.app`
2. Open `ios/SolarMon.xcodeproj`. It's generated from `project.yml`: change that file, not
   the project's build settings in Xcode, then run `brew install xcodegen && cd ios && xcodegen`.
3. Sign in with your Apple ID under Xcode > Settings > Accounts. The signing team is
   `DEVELOPMENT_TEAM` in `project.yml`; someone else building the app sets their own there.
4. Connect the iPhone, turn on Developer Mode on it (Settings > Privacy & Security), pick it as
   the run destination and press Run.

With a free Apple ID the app stops opening after 7 days; run it from Xcode again to renew it.
The Apple Developer Program ($99 a year) makes that a year.

## Reaching the server

The phone needs the Tailscale app, signed in to the same account as the VM. The app uses
`http://solarmon-vm:8080` by default; Settings (the gear) can point it elsewhere, for example
the Mac on home Wi-Fi. Widgets always use the built-in address, which is set by
`SOLARMON_SERVER` in `project.yml`.
