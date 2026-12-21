"""Windows launcher for the bridge, for the logon scheduled task (the systemd service's counterpart).

Runs with pythonw (no console window), writes the log to bridge.log in the project folder, and
restarts the bridge 5 s after it stops (UB500 unplugged, error...), like Restart=always.

  .venv/Scripts/pythonw.exe packaging/airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]
Without an address it uses the AirPods paired in spike-keys.json.
"""

import asyncio
import os
import pathlib
import sys
import time
import traceback

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOG = ROOT / "bridge.log"
MAX_LOG = 5 * 1024 * 1024
RETRY_S = 5


def main() -> None:
    if len(sys.argv) > 2:
        raise SystemExit("usage: airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]")
    address = sys.argv[1] if len(sys.argv) == 2 else None
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    if LOG.exists() and LOG.stat().st_size > MAX_LOG:
        LOG.replace(LOG.with_suffix(".log.old"))
    log = open(LOG, "a", buffering=1, encoding="utf-8")  # line-buffered: readable while it runs
    sys.stdout = sys.stderr = log

    import airpods_bridge  # after the redirection, so import errors land in the log too

    while True:
        try:
            asyncio.run(airpods_bridge.main_async(address))
        except SystemExit as error:  # missing device, cable...: say why and try again later
            print(f"[{time.strftime('%H:%M:%S')}] bridge stopped: {error}")
        except Exception:  # noqa: BLE001 - keep running whatever happens
            traceback.print_exc()
        time.sleep(RETRY_S)


if __name__ == "__main__":
    main()
