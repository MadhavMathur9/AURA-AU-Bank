"""Serve the synthetic demo site (demo_site/) on 127.0.0.1 for offline crawling.

Usage: python scripts/serve_demo_site.py [--port 8765]
"""
import argparse
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "common")]

from crawler.demo_server import start_server  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    srv, _ = start_server(args.port)
    print(f"Serving {srv.root} at {srv.origin}/ (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
