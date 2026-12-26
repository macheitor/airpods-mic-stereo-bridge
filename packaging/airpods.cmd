@echo off
rem airpods                    connect the AirPods to this PC now
rem airpods mic on^|off^|auto    microphone always on, always off, or only while an app records
rem airpods mic                how the microphone is now
setlocal
set "ROOT=%~dp0.."
if "%~1"=="" (set "ARGS=--claim") else if /i "%~1"=="mic" (set "ARGS=--mic %~2") else (
  echo usage: airpods ^| airpods mic [on^|off^|auto]
  exit /b 2
)
"%ROOT%\.venv\Scripts\python.exe" "%ROOT%\airpods_bridge.py" %ARGS%
