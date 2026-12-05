"""Executable shipped with the Linux x86-64 application."""
import os
from pathlib import Path


def binary():
    path = Path(__file__).resolve().parent / "runtime/mihomo"
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError("缺少内置代理内核，请重新运行独立版的 install.sh。")
    return str(path)
