#!/usr/bin/env python3
"""Wait for a local llama.cpp server to finish initialization."""

import sys
import time
import urllib.error
import urllib.request


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        print("usage: wait-for-gpu.py PORT", file=sys.stderr)
        return 2
    port = int(sys.argv[1])
    deadline = time.monotonic() + 600
    url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return 0
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(2)
    print(f"GPU server on port {port} did not become ready in 600 seconds", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
