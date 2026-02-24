#!/usr/bin/env python3
"""
Rate Limiting CLI Simulator

- Sliding 30-second window per client
- Default limit: 5 requests / 30 seconds
- Premium clients:
    John:    10 requests
    Terry:   15 requests
    Michael: 20 requests
    Eric:    30 requests

Responses are mocked as HTTP 200 or 429.
"""

import sys
import json
import time
import re
import fcntl
import argparse
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable

# ---- Configuration ----

STATE_FILE = Path.home() / ".local" / "share" / "rate_limiter" / "state.json"
DEFAULT_LIMIT = 5
WINDOW_SECONDS = 30

PREMIUM_LIMITS: dict[str, int] = {
    "john": 10,
    "terry": 15,
    "michael": 20,
    "eric": 30,
}

# ---- Helpers ----

def get_client_limit(client_id: str) -> int:
    """Return rate limit for a client, using premium overrides if present."""
    return PREMIUM_LIMITS.get(client_id.lower(), DEFAULT_LIMIT)


def validate_client_id(client_id: str) -> bool:
    """Validate client ID is strictly alphanumeric."""
    return bool(re.fullmatch(r"[A-Za-z0-9]+", client_id))


@dataclass
class ClientState:
    """
    Per-client state: timestamps (float seconds) of past requests.

    We store only timestamps and prune anything older than WINDOW_SECONDS.
    """
    requests: list[float]

    def to_dict(self) -> dict:
        return {"requests": self.requests}

    @classmethod
    def from_dict(cls, data: dict) -> "ClientState":
        return cls(requests=list(data.get("requests", [])))


class StateManager:
    """Load / save all client states to a single JSON file."""

    def __init__(self, state_file: Path = STATE_FILE):
        self.state_file = state_file
        self._state: dict[str, ClientState] = {}
        self._lock_fd = None
        self._loaded = False
        self._dirty = False

    def _acquire_lock(self) -> None:
        """Acquire an exclusive lock on the state file."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.touch(exist_ok=True)
        self._lock_fd = open(self.state_file, 'a')
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX)

    def _release_lock(self) -> None:
        """Release the lock on the state file."""
        if self._lock_fd:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            self._lock_fd.close()
            self._lock_fd = None

    def load(self) -> None:
        """Load state from disk. Call this once per process."""
        if self._loaded:
            return

        self._acquire_lock()

        if self.state_file.stat().st_size == 0:
            self._state = {}
            self._loaded = True
            return

        try:
            with self.state_file.open("r", encoding="utf-8") as f:
                raw = json.load(f)
            self._state = {
                client_id: ClientState.from_dict(data)
                for client_id, data in raw.items()
                if isinstance(data, dict)
            }
        except (OSError, json.JSONDecodeError):
            self._state = {}

        self._loaded = True

    def save(self) -> None:
        """Save state to disk only if mutated, then release lock."""
        if not self._loaded:
            return

        try:
            if self._dirty:
                tmp_path = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
                data = {cid: cs.to_dict() for cid, cs in self._state.items()}
                with tmp_path.open("w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                tmp_path.replace(self.state_file)
        finally:
            self._release_lock()

    def get_client(self, client_id: str) -> ClientState:
        """Return existing client state or create a new empty one."""
        if client_id not in self._state:
            self._state[client_id] = ClientState(requests=[])
        return self._state[client_id]

    def get_all_clients(self) -> list[str]:
        return sorted(self._state.keys())

    def add_request(self, client_id: str, ts: float) -> None:
        """Record a new request timestamp for a client (does NOT save)."""
        client = self.get_client(client_id)
        client.requests.append(ts)
        self._dirty = True

    def clean_old_requests(self, client_id: str, now: float, window: float = WINDOW_SECONDS) -> None:
        """
        Remove all requests older than `window` seconds (does NOT save).

        This provides the sliding-window behavior: at each operation we discard timestamps outside [now - window, now].
        """
        client = self.get_client(client_id)
        cutoff = now - window
        pruned = [t for t in client.requests if t > cutoff]
        if len(pruned) != len(client.requests):
            client.requests = pruned
            self._dirty = True


class RateLimiter:
    """Core rate limiting logic"""

    def __init__(self, state_manager: StateManager):
        self.state = state_manager

    def check_request(self, client_id: str) -> tuple[int, dict]:
        """
        Simulate receiving a request.

        Returns:
            (status_code, response_payload_dict)
        """
        now = time.time()

        self.state.clean_old_requests(client_id, now)

        client = self.state.get_client(client_id)
        limit = get_client_limit(client_id)
        used = len(client.requests)

        if used >= limit:
            return 429, {
                "error": "Too many requests",
                "message": (
                    f"Maximum number of requests ({limit}) reached in the last "
                    f"{WINDOW_SECONDS} seconds"
                ),
                "limit": limit,
                "used": used,
                "window_seconds": WINDOW_SECONDS,
            }

        self.state.add_request(client_id, now)
        used = len(client.requests)

        return 200, {
            "status": "OK",
            "message": "Request accepted",
            "limit": limit,
            "used": used,
            "window_seconds": WINDOW_SECONDS,
        }

    def get_status(self, client_id: str) -> dict:
        """Return detailed status for a client."""
        now = time.time()

        self.state.clean_old_requests(client_id, now)
        client = self.state.get_client(client_id)
        limit = get_client_limit(client_id)

        used = len(client.requests)
        is_rate_limited = used >= limit

        age_newest = None
        if client.requests:
            newest_ts = max(client.requests)
            age_newest = now - newest_ts

        time_left = 0.0
        if is_rate_limited and client.requests:
            oldest_ts = min(client.requests)
            time_left = WINDOW_SECONDS - (now - oldest_ts)
            time_left = max(0.0, time_left)

        return {
            "client_id": client_id,
            "rate_limit": limit,
            "used_requests": used,
            "age_newest_request_sec": round(age_newest, 3) if age_newest is not None else None,
            "time_till_next_request_sec": round(time_left, 3),
            "is_rate_limited": is_rate_limited,
        }


def create_parser() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = argparse.ArgumentParser(
        prog="rate_limiter.py",
        description="Rate Limiting CLI Simulator - Simulates API rate limiting with sliding window",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
RULES:
  - Sliding window: last {WINDOW_SECONDS} seconds per client
  - Default limit: {DEFAULT_LIMIT} requests / {WINDOW_SECONDS} seconds
  - Premium clients:
      john:    10 / {WINDOW_SECONDS}s
      terry:   15 / {WINDOW_SECONDS}s
      michael: 20 / {WINDOW_SECONDS}s
      eric:    30 / {WINDOW_SECONDS}s

CLIENT ID:
  - Must be alphanumeric only (A-Z, a-z, 0-9)
  - Case-insensitive

EXAMPLES:
  %(prog)s request john
  %(prog)s status john
  %(prog)s list
"""
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    subparsers.add_parser("request", help="Simulate an API request for the specified client").add_argument(
        "client_id", type=str, help="Client identifier (alphanumeric only)"
    )

    subparsers.add_parser("status", help="Show rate limit status for the specified client").add_argument(
        "client_id", type=str, help="Client identifier (alphanumeric only)"
    )

    subparsers.add_parser("list", help="List all known clients")

    return parser


def cmd_request(args: argparse.Namespace, rate_limiter: RateLimiter, state_manager: StateManager) -> int:
    """Handle the 'request' command."""
    status_code, payload = rate_limiter.check_request(args.client_id)

    print(f"HTTP {status_code}")
    for key, value in payload.items():
        print(f"  {key}: {value}")

    return 0 if status_code == 200 else 1


def cmd_status(args: argparse.Namespace, rate_limiter: RateLimiter, state_manager: StateManager) -> int:
    """Handle the 'status' command."""
    status = rate_limiter.get_status(args.client_id)

    print(f"Client: {status['client_id']}")
    print(f"  Rate limit: {status['rate_limit']} requests per {WINDOW_SECONDS}s window")
    print(f"  Requests used: {status['used_requests']}")

    if status["age_newest_request_sec"] is None:
        print("  Age of newest request: N/A")
    else:
        print(f"  Age of newest request: {status['age_newest_request_sec']:.3f}s")

    print(f"  Time till next non-rate-limited request: {status['time_till_next_request_sec']:.3f}s")
    print(f"  Currently rate limited: {'Yes' if status['is_rate_limited'] else 'No'}")

    return 0


def cmd_list(args: argparse.Namespace, rate_limiter: RateLimiter, state_manager: StateManager) -> int:
    """Handle the 'list' command."""
    clients = state_manager.get_all_clients()

    if not clients:
        print("No known clients yet. Issue some 'request' commands first.")
        return 0

    print("Known clients:")
    for cid in clients:
        limit = get_client_limit(cid)
        print(f"  - {cid} (limit: {limit} requests / {WINDOW_SECONDS}s)")

    return 0


def main() -> None:
    parser = create_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command in ("request", "status"):
        client_id = args.client_id.lower()
        if not validate_client_id(client_id):
            print("Error: client_id must be alphanumeric (A-Z, a-z, 0-9)")
            sys.exit(1)
        args.client_id = client_id

    state_manager = StateManager()
    state_manager.load()
    rate_limiter = RateLimiter(state_manager)

    command_handlers: dict[str, Callable[..., int]] = {
        "request": cmd_request,
        "status": cmd_status,
        "list": cmd_list,
    }

    handler = command_handlers.get(args.command)
    if handler:
        exit_code = handler(args, rate_limiter, state_manager)
        state_manager.save()
        sys.exit(exit_code)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
