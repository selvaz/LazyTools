"""Wake a Plan in fresh processes until it reaches a terminal or lead state."""

import argparse
import json
import math
import subprocess
import sys
import time

from .run import BUSY, WAITING


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=30)
    parser.add_argument("runner_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if not args.runner_args or not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("Supply a produce or land command and a positive interval")
    command = [sys.executable, "-B", "-m", "lazytools.pipeline.run", *args.runner_args]
    while True:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
        output = result.stdout.splitlines()
        for line in output:
            print(line, flush=True)
        if result.returncode not in {WAITING, BUSY}:
            return result.returncode
        event = json.loads(output[-1])
        delay = max(args.interval, event.get("wake_at", 0) - time.time())
        time.sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
