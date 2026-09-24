@echo off
REM ─────────────────────────────────────────────────────────────────────────
REM  alien-dp100-bridge.bat  -  ALIENTEK DP100 SCPI bridge, Windows workstation
REM  The DP100 is found automatically by USB VID:PID; no COM port to set.
REM ─────────────────────────────────────────────────────────────────────────

set TCP_PORT=5026

echo.
echo  ALIENTEK DP100 SCPI bridge
echo  TCP address : 127.0.0.1:%TCP_PORT%  (this PC only)
echo  Keep this window open.  Ctrl-C to stop.
echo.

python "%~dp0alien_dp100_bridge.py" --host 127.0.0.1 --tcp-port %TCP_PORT%

echo.
echo  Bridge stopped.
pause
