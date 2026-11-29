#!/usr/bin/env python3
"""systemctl boundary for an isolated deployment; runs the real Mini App binary."""

import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen


def main():
    root = Path(os.environ['CPBOT_MAINTENANCE_LAB'])
    binary = root / 'server-copy/.runtime/cpbot-go'
    unit = sys.argv[-1]
    action = sys.argv[1]
    mini = unit == 'cpbot-mini-app.service'
    active = root / ('mini.pid' if mini else 'service-active')
    log = root / 'service.log'

    def record(text):
        with log.open('a') as out:
            out.write(text + '\n')

    def healthy():
        try:
            with urlopen('http://' + os.environ['CPBOT_MINI_APP_LISTEN'] + '/healthz', timeout=0.3) as response:
                return response.status == 200
        except (OSError, URLError):
            return False

    def stop():
        if mini and active.exists():
            try:
                os.kill(int(active.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(100):
                if not healthy():
                    break
                time.sleep(0.05)
        active.unlink(missing_ok=True)

    def start():
        if not mini:
            # Polling E2E runs separately. Do not contact Telegram in maintenance tests.
            with open(os.environ['DATABASE_PATH'] + '.lock', 'a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    record('polling start refused: data lock is held')
                    return 1
            source = (root / 'server-copy/cmd/cpbot/main.go').read_text()
            command = 'run' if '验收：新版启动失败' in source else 'check'
            if (root/'mini.pid').exists() and healthy():
                record('mini healthy during binary replacement')
            with log.open('a') as out:
                result = subprocess.run([binary, command], stdout=out, stderr=subprocess.STDOUT)
            if result.returncode:
                return result.returncode
            active.touch()
            return 0
        with (root/'mini-service.log').open('a') as out:
            process = subprocess.Popen([binary, 'serve-mini-app'], cwd=binary.parents[1],
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        active.write_text(str(process.pid))
        for _ in range(100):
            if process.poll() is not None:
                return process.returncode or 1
            if healthy():
                record('mini ready ' + str(process.pid))
                return 0
            time.sleep(0.05)
        stop()
        return 1

    record(action + ' ' + unit)
    if action == 'is-active':
        if mini and (root/'mini-missing').exists():
            return 4
        return 0 if (healthy() if mini else active.exists()) else 3
    if action == 'stop':
        stop()
        return 0
    if action in ('restart', 'try-restart'):
        if action == 'try-restart' and not active.exists():
            return 0
        stop()
    if action in ('start', 'restart', 'try-restart'):
        return start()
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
