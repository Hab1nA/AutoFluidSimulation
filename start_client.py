"""启动 Rust TUI 客户端（纯 API 客户端）。"""

from __future__ import annotations

import os
import subprocess
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

from utils.tui_launcher import (  # noqa: E402
    find_rust_tui_binary,
    print_rust_tui_not_found_help,
)

if __name__ == "__main__":
    rust_bin = find_rust_tui_binary(PROJECT_DIR)
    if not rust_bin:
        print_rust_tui_not_found_help(PROJECT_DIR)
        sys.exit(1)
    env = os.environ.copy()
    env.setdefault("AUTOFLUID_API_URL", "http://127.0.0.1:8787")
    print(f"正在启动 Rust TUI 客户端: {rust_bin}")
    print(f"  daemon API: {env['AUTOFLUID_API_URL']}")
    try:
        result = subprocess.run([rust_bin], cwd=PROJECT_DIR, env=env)
        sys.exit(result.returncode)
    except KeyboardInterrupt:
        sys.exit(0)
