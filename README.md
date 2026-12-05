# AI 线路优选

Linux 桌面工具，合并多份 Clash / Mihomo 订阅，为 Gemini（含 Antigravity）、Claude 和 GPT（含 Codex）分别检测和选择主备线路。每台电脑按自己的网络情况评分。普通换线作用于新连接，已中断的模型输出需要客户端重试。

独立订阅模式默认使用 Mihomo。添加订阅后，后台会自动选线。实际使用的本地代理连续失败、备用内核连续两轮复测通过时，工具会自动切换内核并验证恢复情况。打开「本地代理」可查看最近一次接管结果。

## 安装

从 [Releases](https://github.com/Nexus-H313/ai-route/releases) 下载 Linux x86-64 安装包。在带用户级 systemd 的 Ubuntu 桌面上解压安装：

```sh
tar -xzf ai-route-linux-x86_64.tar.gz
cd gemini-route
./install.sh
ai-route gui
```

打开「订阅管理」，自行选择 URL、本地 YAML 文件或二维码。二维码可从图片识别，也可使用摄像头扫描。全新 GNOME 桌面首次导入后会自动接管系统代理，从收藏栏启动 Antigravity 即可。已有系统代理或手动恢复过原设置时，可在「本地代理」点击「设为系统代理」。三种 AI 服务优先按各自的线路分流，局域网和命中中国大陆规则的目标直连，其余流量默认跟随 Gemini，也可改选 GPT/Codex 或 Claude。在「本地代理」页可复制 HTTP / SOCKS5 地址。首选端口为 `8899`，被占用时自动选择并记住备用端口。关闭窗口后后台检测仍会运行。支持格式、依赖和选线规则见[使用说明](outputs/gemini-route/使用说明.md)。

## 从源码运行

源码在 `outputs/gemini-route/`，回归测试在 `work/`。安装包已包含经过校验的 Mihomo 和 sing-box。直接从 Git 检出时，可在仓库根目录按下面的步骤取回相同版本：

```sh
(
  set -eu
  cd outputs/gemini-route/runtime
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fL --retry 2 -o "$tmp/mihomo.gz" https://github.com/MetaCubeX/mihomo/releases/download/v1.19.33/mihomo-linux-amd64-compatible-v1.19.33.gz
  (cd "$tmp" && echo '386508bfb1c72c43b6a0eda73708ecdce82546581b0ebcb16366c53757c622b6  mihomo.gz' | sha256sum -c -)
  gzip -dc "$tmp/mihomo.gz" > "$tmp/mihomo"
  curl -fL --retry 2 -o "$tmp/sing-box.tar.gz" https://github.com/SagerNet/sing-box/releases/download/v1.14.7/sing-box-1.14.7-linux-amd64.tar.gz
  (cd "$tmp" && echo 'f75e976ec0159c7d4734708d66247303a3f5c923614aa37c5764bfd82e57b97a  sing-box.tar.gz' | sha256sum -c -)
  tar -xOzf "$tmp/sing-box.tar.gz" sing-box-1.14.7-linux-amd64/sing-box > "$tmp/sing-box"
  cp qr-decode "$tmp/"
  (cd "$tmp" && sha256sum -c -) < SHA256SUMS
  install -m 755 "$tmp/sing-box" ./sing-box
  install -m 755 "$tmp/mihomo" ./mihomo
)
./outputs/gemini-route/install.sh
```

在仓库根目录运行 `./work/run-tests.sh`。测试使用 Xvfb 和独立 D-Bus 会话，GTK 测试窗口只出现在虚拟显示器里。测试机需要 `xvfb`、`xauth` 和 `dbus-run-session`。第三方组件的出处和许可证见[内核](outputs/gemini-route/runtime/来源.md)和[品牌标志](outputs/gemini-route/brand/SOURCES.md)。
