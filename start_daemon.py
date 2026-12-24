"""启动 AutoFluid daemon（兼容旧入口）。"""

from __future__ import annotations

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

from autofluid.api.server import run_server  # noqa: E402


if __name__ == "__main__":
    print("AutoFluid daemon (autofluidd)")
    print("提示: 生产环境建议以 systemd 服务运行 `python -m autofluid serve`")
    run_server()
