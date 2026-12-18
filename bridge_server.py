"""Absolute-path launcher for native MCP clients (no pip install / cwd needed)."""
from session_bridge.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
