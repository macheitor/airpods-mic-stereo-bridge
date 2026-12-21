"""Windows launcher for the bridge, for the logon scheduled task (the systemd service's counterpart).

Runs with pythonw (no console window) and keeps the bridge running as a child process, with its
output in bridge.log in the project folder. When the bridge exits (UB500 unplugged, adapter stuck,
error...) it starts it again 5 s later, like Restart=always. A child process, not asyncio.run here:
if the USB adapter gets stuck the bridge can only get out by exiting the whole process.

  .venv/Scripts/pythonw.exe packaging/airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]
Without an address it uses the AirPods paired in spike-keys.json.
"""

import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOG = ROOT / "bridge.log"
MAX_LOG = 5 * 1024 * 1024
RETRY_S = 5
# python.exe, not pythonw: a console program writes reliably to the log file; no window is opened
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


def main() -> None:
    if len(sys.argv) > 2:
        raise SystemExit("usage: airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]")
    command = [str(PYTHON), "-u", str(ROOT / "airpods_bridge.py"), *sys.argv[1:]]
    while True:
        if LOG.exists() and LOG.stat().st_size > MAX_LOG:
            LOG.replace(LOG.with_suffix(".log.old"))
        with open(LOG, "a", buffering=1, encoding="utf-8") as log:
            try:
                # The bridge raises its own priority (win_backend.raise_priority).
                code = subprocess.call(
                    command,
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},  # the log is UTF-8, not the ANSI code page
                )
                log.write(f"[{time.strftime('%H:%M:%S')}] bridge exited (code {code}): restarting in {RETRY_S} s\n")
            except OSError as error:  # no virtual environment...
                log.write(f"[{time.strftime('%H:%M:%S')}] cannot start the bridge: {error}\n")
        time.sleep(RETRY_S)


if __name__ == "__main__":
    main()
