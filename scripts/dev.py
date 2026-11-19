#!/usr/bin/env python3
"""Start local FastAPI + Vite; terminate both children together on Ctrl-C."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
processes = []


def stop(*_args):
    for process in processes:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)


def main():
    for folder, command in [('backend', ['uv', 'sync']), ('frontend', ['pnpm', 'install', '--frozen-lockfile'])]:
        subprocess.run(command, cwd=ROOT / folder, check=True)
    subprocess.run(['uv', 'run', 'alembic', 'upgrade', 'head'], cwd=ROOT/'backend', check=True)
    for folder, command in [('backend', ['uv', 'run', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '4318']), ('frontend', ['pnpm', 'dev'])]:
        processes.append(subprocess.Popen(command, cwd=ROOT / folder, start_new_session=True))
    print('\nFKJOB: http://127.0.0.1:5178\nAPI: http://127.0.0.1:4318/docs\n', flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while all(p.poll() is None for p in processes):
            time.sleep(.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop()


if __name__ == '__main__':
    main()
