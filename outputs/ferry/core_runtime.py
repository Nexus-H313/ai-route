"""Verified executables shipped with the Ferry application."""
import os

import platform_ops


def binary(engine="mihomo"):
    if engine not in ("mihomo", "sing-box"):
        raise ValueError("未知代理内核")
    filename = engine + (".exe" if platform_ops.IS_WINDOWS else "")
    path = platform_ops.resource_dir() / "runtime" / filename
    if not path.is_file() or (not platform_ops.IS_WINDOWS and not os.access(path, os.X_OK)):
        raise RuntimeError(f"缺少内置代理内核 {engine}，请检查安装包是否完整。")
    return str(path)
