"""Wake a Plan in fresh processes until it reaches a terminal or lead state."""

import argparse
import json
import subprocess
import sys
import time

from .run import BLOCKED, BUSY, NEEDS_DECISION, WAITING, ArgumentParser, positive_seconds

LIMIT_REACHED = 4
MAX_WAKES = 720
MAX_WALL = 8 * 3600


def limit_reached(option: str) -> int:
    print(f"Waker reached {option}. Resume the same command to continue from its checkpoint.", file=sys.stderr)
    return LIMIT_REACHED


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=positive_seconds, default=30)
    parser.add_argument("--max-wakes", type=int, default=MAX_WAKES, help="maximum runner invocations (default: 720)")
    parser.add_argument("--max-wall", type=positive_seconds, default=MAX_WALL,
                        help="wall-clock limit in seconds (default: 28800)")
    parser.add_argument("runner_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.max_wakes <= 0:
        parser.error("--max-wakes must be positive")
    if not args.runner_args:
        parser.error("Supply a pipeline command")
    command = [sys.executable, "-B", "-m", "lazytools.pipeline.run", *args.runner_args]
    deadline = time.monotonic() + args.max_wall
    for wake in range(1, args.max_wakes + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return limit_reached("--max-wall")
        try:
            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=remaining)
        except subprocess.TimeoutExpired:
            return limit_reached("--max-wall")
        output = result.stdout.splitlines()
        for line in output:
            print(line, flush=True)
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr, flush=True)
        if result.returncode == NEEDS_DECISION:
            return NEEDS_DECISION
        try:
            event = json.loads(output[-1]) if output else {}
        except json.JSONDecodeError:
            event = {}
        status = event.get("status") if isinstance(event, dict) else None
        if status in ("unknown", "needs-decision", "needs decision"):
            return NEEDS_DECISION
        if result.returncode not in {WAITING, BUSY}:
            return result.returncode
        if status not in ("waiting", "busy"):
            print("Runner did not report a valid waiting or busy status.", file=sys.stderr)
            return BLOCKED
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return limit_reached("--max-wall")
        if wake == args.max_wakes:
            break
        wake_at = event.get("wake_at", 0)
        delay = max(args.interval, wake_at - time.time()) if isinstance(wake_at, (int, float)) else args.interval
        time.sleep(min(delay, remaining))
    return limit_reached("--max-wakes")


if __name__ == "__main__":
    raise SystemExit(main())
