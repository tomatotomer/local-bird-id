"""Verify a built PyInstaller executable starts, serves /api/health, and exits cleanly."""
import json
import os
import subprocess
import sys
import time
import urllib.request


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python smoke_test_build.py <path-to-binary>")
        return 2

    binary = sys.argv[1]
    port = "5291"
    env = os.environ.copy()
    env["NO_BROWSER"] = "1"
    env["PORT"] = port

    proc = subprocess.Popen([binary], env=env)
    try:
        health = None
        for _ in range(40):
            if proc.poll() is not None:
                print(f"FAIL: Built app exited early with code {proc.returncode}")
                return 1
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
                    if r.status == 200:
                        health = json.loads(r.read().decode("utf-8"))
                        break
            except Exception:
                time.sleep(0.5)

        if not health or not health.get("ok"):
            print("FAIL: Built app never responded on /api/health")
            return 1

        print("Health check OK:", json.dumps(health))

        # Shut down cleanly via /api/shutdown
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            print("Shutdown response:", r.status)

        proc.wait(timeout=10)
        print("Smoke test PASSED!")
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
