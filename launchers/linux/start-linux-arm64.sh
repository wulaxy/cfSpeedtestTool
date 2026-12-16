#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")/../.."

mkdir -p output
LAUNCHER_LOG="$(pwd)/output/launcher-linux-arm64.log"
export CF_XRAY_CORE="$(pwd)/src/cores/Xray-linux-arm64-v8a/xray"

{
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Linux arm64 launcher started."
    echo "Work dir: $(pwd)"
    echo "Xray core: $CF_XRAY_CORE"
} > "$LAUNCHER_LOG"

echo "================================================"
echo "   CF_Speedtest_Tool - Linux arm64 Launcher"
echo "================================================"
echo
echo "Work dir:"
echo "  $(pwd)"
echo
echo "Launcher log:"
echo "  output/launcher-linux-arm64.log"
echo "Runtime log:"
echo "  output/speedtest_run.log"
echo "Results:"
echo "  output/speed_results.txt"
echo

if [ ! -f "src/speedtest.py" ]; then
    echo "ERROR: src/speedtest.py was not found."
    echo "ERROR: src/speedtest.py was not found." >> "$LAUNCHER_LOG"
    exit 1
fi

if [ ! -x "$CF_XRAY_CORE" ]; then
    chmod +x "$CF_XRAY_CORE" 2>/dev/null || true
fi

if [ ! -x "$CF_XRAY_CORE" ]; then
    echo "ERROR: Xray core was not found or is not executable:"
    echo "  $CF_XRAY_CORE"
    echo "ERROR: Xray core was not found or is not executable." >> "$LAUNCHER_LOG"
    exit 1
fi

if command -v python3 >/dev/null 2>&1; then
    echo "Using command: python3 -u src/speedtest.py" >> "$LAUNCHER_LOG"
    exec python3 -u src/speedtest.py
fi

if command -v python >/dev/null 2>&1; then
    echo "Using command: python -u src/speedtest.py" >> "$LAUNCHER_LOG"
    exec python -u src/speedtest.py
fi

echo "ERROR: Python 3 was not found."
echo "ERROR: Python 3 was not found." >> "$LAUNCHER_LOG"
exit 1
