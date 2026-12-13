import subprocess
import sys
import time

import pytest

from solarmon.power import KeepAwake


@pytest.mark.skipif(sys.platform != "darwin", reason="caffeinate is macOS only")
def test_keep_awake_holds_and_releases_assertion():
    k = KeepAwake()
    assert k.start() and k.active
    time.sleep(0.3)
    # Other apps' assertion names aren't always valid UTF-8, so decode leniently.
    out = subprocess.run(["pmset", "-g", "assertions"], capture_output=True).stdout.decode("utf-8", "replace")
    assert "caffeinate" in out and "PreventUserIdleSystemSleep" in out
    k.stop()
    assert not k.active


def test_keep_awake_reports_missing_tool():
    k = KeepAwake()
    k.exe = None
    assert k.start() is False and k.error
