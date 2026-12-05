# AI 线路优选

Linux 桌面工具，合并多份 Clash / Mihomo 订阅，为 Gemini（含 Antigravity）、Claude 和 GPT（含 Codex）分别检测和选择主备线路。每台电脑按自己的网络情况评分。普通换线作用于新连接，已中断的模型输出需要客户端重试。

## 安装

从 [Releases](https://github.com/Nexus-H313/ai-route/releases) 下载 Linux x86-64 安装包。在带用户级 systemd 的 Ubuntu 桌面上解压安装：

```sh
tar -xzf ai-route-linux-x86_64.tar.gz
cd gemini-route
./install.sh
ai-route gui
```

打开「订阅管理」添加订阅，或从本机 Clash 勾选来源。让应用使用本地代理 `127.0.0.1:17893`，再按需要开启定时检测和自动优选。支持格式、依赖和选线规则见[使用说明](outputs/gemini-route/使用说明.md)。

## 从源码运行

源码在 `outputs/gemini-route/`，回归测试在 `work/`。安装包已包含经过校验的 Mihomo。直接从 Git 检出时，可在仓库根目录按下面的步骤取回相同版本：

```sh
(
  set -eu
  cd outputs/gemini-route/runtime
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fL --retry 2 -o "$tmp/mihomo.gz" https://github.com/MetaCubeX/mihomo/releases/download/v1.19.33/mihomo-linux-amd64-compatible-v1.19.33.gz
  (cd "$tmp" && echo '386508bfb1c72c43b6a0eda73708ecdce82546581b0ebcb16366c53757c622b6  mihomo.gz' | sha256sum -c -)
  gzip -dc "$tmp/mihomo.gz" > "$tmp/mihomo"
  (cd "$tmp" && sha256sum -c -) < SHA256SUMS
  install -m 755 "$tmp/mihomo" ./mihomo
)
./outputs/gemini-route/install.sh
```

在有 GTK 显示环境的仓库根目录运行 `/usr/bin/python3 -m unittest discover -s work -p 'test*.py'`。第三方组件的出处和许可证见[内核](outputs/gemini-route/runtime/来源.md)和[品牌标志](outputs/gemini-route/brand/SOURCES.md)。
