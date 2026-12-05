"""Verified executables shipped with the Linux x86-64 application."""
import os
from pathlib import Path


def binary(engine="mihomo"):
    if engine not in ("mihomo", "sing-box"):
        raise ValueError("未知代理内核")
    path = Path(__file__).resolve().parent / "runtime" / engine
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError(f"缺少内置代理内核 {engine}，请重新运行独立版的 install.sh。")
    return str(path)
