"""Windows launcher for the bridge, for the logon scheduled task (the systemd service's counterpart).

Runs with pythonw (no console window) and keeps the bridge running as a child process, with its
output in bridge.log in the project folder. When the bridge exits (UB500 unplugged, adapter stuck,
error...) it starts it again 5 s later, like Restart=always. A child process, not asyncio.run here:
if the USB adapter gets stuck the bridge can only get out by exiting the whole process.

  .venv/Scripts/pythonw.exe packaging/airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]
Without an address it uses the AirPods paired in spike-keys.json.
"""

import ctypes
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOG = ROOT / "bridge.log"
MAX_LOG = 5 * 1024 * 1024
RETRY_S = 2  # restart delay after the bridge exits...
MAX_RETRY_S = 30  # ...doubling up to this while it keeps failing quickly (UB500 unplugged)
RAN_OK_S = 60  # a run this long resets the delay
# python.exe, not pythonw: a console program writes reliably to the log file; no window is opened
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
CREATE_SUSPENDED = 0x4


def kill_with_me():
    """A job object that kills the bridge when this launcher ends (task stopped, logoff...).

    Without it, stopping the task left the bridge running and holding the USB adapter, and the
    next bridge could not open it (LIBUSB_ERROR_ACCESS).
    """
    from ctypes import wintypes

    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (64-bit layout)
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD), ("IoCounters", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    job = kernel32.CreateJobObjectW(None, None)
    limits = Limits(LimitFlags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))  # ExtendedLimitInformation

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)

    def adopt(process: subprocess.Popen) -> None:
        """Puts a process started with CREATE_SUSPENDED in the job, then lets it run: whatever it
        starts (the venv's python.exe starts the real interpreter) is in the job from the start."""
        if not kernel32.AssignProcessToJobObject(job, int(process._handle)):
            print(f"could not tie the bridge to the launcher (error {ctypes.get_last_error()})")
        ntdll.NtResumeProcess(int(process._handle))

    return job, adopt  # keep job referenced: its handle closing (we end) kills the bridge


def main() -> None:
    if len(sys.argv) > 2:
        raise SystemExit("usage: airpods_bridge_windows.pyw [AA:BB:CC:DD:EE:FF]")
    command = [str(PYTHON), "-u", str(ROOT / "airpods_bridge.py"), *sys.argv[1:]]
    _job, adopt = kill_with_me()
    delay = RETRY_S
    while True:
        started = time.monotonic()
        if LOG.exists() and LOG.stat().st_size > MAX_LOG:
            LOG.replace(LOG.with_suffix(".log.old"))
        with open(LOG, "a", buffering=1, encoding="utf-8") as log:
            try:
                # The bridge raises its own priority (win_backend.raise_priority).
                process = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},  # the log is UTF-8, not the ANSI code page
                )
                adopt(process)  # the venv's python.exe starts the real one as its child: also in the job
                code = process.wait()
            except OSError as error:  # no virtual environment...
                code = f"cannot start: {error}"
            # Quick after a one-off failure (3: the watchdog, after a stuck USB) or a long run;
            # backing off while it keeps failing right away (UB500 unplugged)
            if code == 3 or time.monotonic() - started > RAN_OK_S:
                delay = RETRY_S
            else:
                delay = min(delay * 2, MAX_RETRY_S)
            log.write(f"[{time.strftime('%H:%M:%S')}] bridge exited ({code}): restarting in {delay} s\n")
        time.sleep(delay)


if __name__ == "__main__":
    main()
