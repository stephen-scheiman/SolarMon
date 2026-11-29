"""Keep the Mac from idle-sleeping while SolarMon runs.

A sleeping Mac stops receiving the MATE3s UDP stream (overnight it only wakes for ~30 s
every ~15 min), so `solarmon run` holds a "prevent idle system sleep" assertion through
macOS's own `caffeinate`. The display can still sleep. Closing a laptop's lid still sleeps
the machine. `caffeinate -w <pid>` ends by itself when SolarMon exits, even after a crash.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

CAFFEINATE = "/usr/bin/caffeinate"


class KeepAwake:
    def __init__(self, pid: int | None = None, exe: str | None = None):
        self.pid = pid or os.getpid()
        self.exe = exe or (CAFFEINATE if os.path.exists(CAFFEINATE) else shutil.which("caffeinate"))
        self.proc: subprocess.Popen | None = None
        self.error: str | None = None

    @property
    def active(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        if sys.platform != "darwin" or not self.exe:
            self.error = "caffeinate not available (macOS only)"
            return False
        try:
            # -i: prevent idle system sleep; -w: release when this process exits
            self.proc = subprocess.Popen(
                [self.exe, "-i", "-w", str(self.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            self.error = str(e)
            return False
        return True

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
