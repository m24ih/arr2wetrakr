import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required for browser timer test")
def test_login_poll_stops_on_terminal_states():
    script = Path(__file__).with_name("login_timer_test.js")
    subprocess.run(["node", str(script)], check=True, timeout=10)
