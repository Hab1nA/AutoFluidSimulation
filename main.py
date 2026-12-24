"""AutoFluid 总入口：兼容旧参数，转发到 autofluid CLI / TUI。"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

from autofluid.cli import main as cli_main  # noqa: E402
from utils.tui_launcher import (  # noqa: E402
    find_rust_tui_binary,
    print_rust_tui_not_found_help,
)


def _launch_client() -> int:
    rust_bin = find_rust_tui_binary(PROJECT_DIR)
    if not rust_bin:
        print_rust_tui_not_found_help(PROJECT_DIR)
        return 1
    env = os.environ.copy()
    env.setdefault("AUTOFLUID_API_URL", "http://127.0.0.1:8787")
    return subprocess.run([rust_bin], cwd=PROJECT_DIR, env=env).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoFluid 入口")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--daemon", action="store_true", help="启动 daemon (serve)")
    group.add_argument("--agent", action="store_true", help="启动 worker agent")
    group.add_argument("--client", action="store_true", help="启动 Rust TUI 客户端")
    group.add_argument("--status", action="store_true", help="查看 daemon 状态")
    parser.add_argument("--config", help="配置文件路径")
    args, rest = parser.parse_known_args(argv)

    if args.client:
        return _launch_client()
    if args.status:
        return cli_main([*rest, "status"])
    if args.daemon:
        subcommand = "serve"
    elif args.agent:
        subcommand = "agent"
    else:  # pragma: no cover - argparse enforces exclusivity
        parser.print_help()
        return 2
    if args.config:
        return cli_main([subcommand, "--config", args.config, *rest])
    return cli_main([subcommand, *rest])


if __name__ == "__main__":
    raise SystemExit(main())
