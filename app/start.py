"""Runs the dashboard and the collector together, for hosts that run one container (such as Railway)."""
import os
import signal
import subprocess
import sys
import time


def main():
    web = [sys.executable, "-m", "uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", os.getenv("PORT", "8000"),
           "--proxy-headers", "--forwarded-allow-ips", "*"]
    procs = [subprocess.Popen(web), subprocess.Popen([sys.executable, "-m", "app.worker"])]
    stopping = []
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stopping.append(1))
    while not stopping and all(p.poll() is None for p in procs):
        time.sleep(1)
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
    sys.exit(0 if stopping else 1)  # a crash of either part makes the host restart both


if __name__ == "__main__":
    main()
