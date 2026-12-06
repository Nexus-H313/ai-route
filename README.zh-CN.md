<p align="center">
  <img src="outputs/ferry/ferry.svg" alt="Ferry 应用图标" width="76" height="76">
</p>

<h1 align="center">Ferry</h1>

<p align="center">
  <strong>专为 Gemini（Antigravity）、Claude 与 GPT（Codex）打造的 Linux &amp; Windows 桌面 AI 线路优选与容灾代理。</strong><br>
  双入口业务语义探测 · 内核级 TCP 重传淘汰 · Mihomo ↔ sing-box 双内核自动容灾热切换
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="https://github.com/Nexus-H313/ai-route/releases"><img src="https://img.shields.io/github/v/release/Nexus-H313/ai-route?style=flat-square" alt="Release"></a>
  <img src="https://img.shields.io/badge/platform-Ubuntu%20Linux%20%7C%20Windows%20x86--64-E95420?style=flat-square" alt="Ubuntu Linux | Windows x86-64">
  <img src="https://img.shields.io/badge/cores-Mihomo%20%2B%20sing--box-0068D6?style=flat-square" alt="Mihomo + sing-box">
</p>

<p align="center">
  <img src="docs/screenshots/home.png" alt="Ferry 首页：同时展示 Gemini、Claude、GPT/Codex 的主备线路与过去 1 小时响应趋势及自动容灾恢复曲线" width="960">
</p>

---

## 为什么做 Ferry？

通用 Clash / sing-box 客户端通常用 `generate_204` 测延迟来选线，但在重度使用 AI 编程与对话工具时经常失灵：节点 `204` 只有 40ms，打开却遇到**地区封锁、人机验证页、API 403 拦截，或者高 TCP 丢包重传导致模型流式输出频繁卡死**。

**Ferry** 可以合并多份 Clash / Mihomo 订阅，在每台电脑上按自身真实网络状况，为 **Gemini（含 Antigravity）**、**Claude** 和 **GPT（含 Codex）** 分别探测、评分并自动维护各自的主备线路。

| 能力对比 | 通用 Clash / sing-box 客户端 | **Ferry** |
| :--- | :--- | :--- |
| 线路可用性探测 | 通用 `204` / ICMP 延迟 | **无凭据双入口业务校验**（网页 + 模型认证接口，识别地区封锁与验证页） |
| 丢包 / 对话卡死识别 | 不检测 | **按隔离进程采样内核 `TCP_INFO` 重传字节占比（`ss`）**，淘汰连续高重传节点（≥ 15%） |
| 多 AI 独立选线 | 共用单一策略组或手动切 | **三家 AI 各自独立主备线、历史评分与同地区优先策略** |
| 内核卡死 / 转发失效 | 手动排查切换 | **Mihomo ↔ sing-box 双内核自动容灾**（两轮复测、避让活跃传输、验收与失败回滚） |
| 应用故障联动 | 仅靠定时轮询 | 监听**实际代理拨号失败**与 **Antigravity 客户端日志**，异常时提前复测 |

---

## 界面预览

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/screenshots/ranking.png" alt="Ferry AI 线路排名与 TCP 重传监控">
      <p align="center"><sub><strong>按 AI 服务的独立线路排名与 TCP 重传检测</strong> — 双端 P90 耗时、出口地区、低/高重传分级与自动优选。</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/screenshots/proxy.png" alt="Ferry 本地代理与双内核对照复测">
      <p align="center"><sub><strong>本地代理与双内核对照接管</strong> — GNOME 系统代理自动接管、非大陆流量分流及 Mihomo / sing-box 并行复测。</sub></p>
    </td>
  </tr>
</table>

---

## 核心特性

- **真实 AI 入口探测（不携带账户凭据或对话内容）**
  - **Gemini / Antigravity**：校验 Gemini 网页主文档（过滤 `<script>`/`<style>` 避免多语言包误判）与 Antigravity 未登录 401 认证响应。
  - **Claude**：校验 `claude.ai/robots.txt` 与 Anthropic Messages API 认证错误格式，并支持按需查看出口信誉、DNS、WebRTC 与浏览器环境体检。
  - **GPT / Codex**：校验 ChatGPT 首页与 Codex Responses 未登录认证响应。
- **可用性优先 + 慢速自动切快 + TCP 重传淘汰**
  - 候选复核为不同节点启动独立临时进程，通过 `ss` 采集真实 `bytes_sent` / `bytes_retrans`，即使共用入口域名也能精准区分各自重传率。
  - 连续两轮失败优先保障可用立即切换（即使处于手动保护期也会自动救火）；同时支持连续高重传（≥ 15%）与明显偏慢线路自动切换至持续更快的达标候选（综合评分改善 ≥ 20% 且 0.20 秒、连续两轮领先），健康时优先同地区保稳，明显变慢（P90 > 2.5 秒）或断线时允许跨地区切快。
- **双内核（Mihomo + sing-box）自动容灾**
  - 独立订阅模式默认使用 Mihomo，内置经过校验的 sing-box 作为备用内核。
  - 实际代理连续失败且备用内核在临时端口连续两轮复测通过时自动接管，接管前避让正在传输的活跃连接，接管后实测 SOCKS5 与真实入口，失败自动回退原内核。
- **多订阅合并、统计与桌面深度集成**
  - 支持 URL、本地 YAML 文件、图片或摄像头二维码（内置轻量 C 版 `quirc` 本地识别），以及从 Clash Verge 直接导入远程订阅；自带多订阅胜率/流量横向统计与按应用的最近连接记录。
  - 支持 GNOME AppIndicator 顶栏托盘（关窗收起到托盘、启停随内核真实状态同步、停止后切回直连并暂停检测），自动同步 GNOME 系统代理与 Antigravity 桌面启动器；切换 Wi-Fi / 有线出口或 DNS（含纯 IPv6 环境）时独立代理自动重载。
  - 探测与运行配置通过 `memfd_create` 内存文件描述符传递，凭据不落盘；内置二进制与大陆/局域网规则集均做 SHA-256 校验。

> 说明：普通换线作用于新连接，已中断的模型流式输出仍需客户端重试。

---

## 安装

从 [Releases](https://github.com/Nexus-H313/ai-route/releases) 下载对应平台安装包：

### Linux x86-64（Ubuntu / Debian 桌面）

- **`.deb` 安装包（Ubuntu / Debian 推荐）**：自动拉齐 GTK3 / Python 全部系统依赖，支持界面内非打扰小红点检测更新并通过系统授权框（`pkexec`）SHA-256 校验一键升级：

```sh
sudo apt install ./ferry-linux-x86_64.deb
ferry gui
```

- **用户目录压缩包（免 `sudo`，支持界面内非打扰小红点更新与 SHA-256 一键原地升级）**：

```sh
tar -xzf ferry-linux-x86_64.tar.gz
cd ferry
./install.sh
ferry gui
```

同时支持 GNOME（`gsettings`）与 KDE Plasma（`kioslaverc`）系统代理自动接管。卸载用户目录版可直接运行 `ferry uninstall`（默认保留订阅与统计，加 `--purge` 一并清空）。

### Windows x86-64（Windows 10 / 11）

- **标准安装版（推荐）**：下载 `ferry-windows-x86_64-setup.exe` 直接双击安装（免管理员权限，默认安装到 `%LOCALAPPDATA%\Programs\Ferry`，自动创建桌面与开始菜单快捷方式，支持在 Windows「已安装的应用」中一键卸载）。
- **便携绿色版**：下载 `ferry-windows-x86_64.zip` 解压后直接双击运行 `Ferry\Ferry.exe`。

Windows 版内置 PySide6 桌面界面、系统托盘（关窗收起到托盘、支持开机静默自启）、Mihomo / sing-box 双内核、本地二维码图片识别、Win32 Job Object 防子进程残留、以及自动检测更新与 SHA-256 校验一键静默升级。

> Windows 首次运行说明：
> - 由于安装包暂未购买商业代码签名证书，Windows SmartScreen 可能会提示「Windows 已保护你的电脑」，点击 **「更多信息」→「仍要运行」** 即可。
> - 点击「启动代理」后，Ferry 会同步接管 Windows 系统代理并写入用户级 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量；**已打开的 Antigravity 或命令行终端重启一次**即可走上 Ferry 代理。
> - 订阅、统计与历史记录保存在 `%LOCALAPPDATA%\Ferry`，重装或升级不会丢失。

1. 打开「订阅管理」，自行选择 URL、本地 YAML 文件或二维码（图片识别 / Linux 摄像头扫码）添加订阅。
2. 点击窗口右上角或托盘菜单的「启动代理」，后台会按设置自动选线。Ubuntu GNOME 和 Windows 桌面均会自动接管系统代理，重启或启动 Antigravity 即可使用。
3. 三种 AI 服务优先按各自线路分流，局域网和命中中国大陆规则的目标直连，其余流量默认跟随 Gemini，也可改选 GPT/Codex 或 Claude。首选端口为 `8899`，被占用时自动选择并记住备用端口。

完整命令行用法、支持协议、系统依赖和选线规则见 [使用说明](outputs/ferry/使用说明.md)。

---

## 从源码运行与测试

源码位于 [`outputs/ferry/`](outputs/ferry/)，回归测试位于 [`work/`](work/)。发布安装包已包含经过校验的 Mihomo 和 sing-box；直接从 Git 检出时，可在仓库根目录按以下步骤取回相同版本：

```sh
(
  set -eu
  cd outputs/ferry/runtime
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
./outputs/ferry/install.sh
```

在仓库根目录运行全量回归测试（181 项，包含 Xvfb + 独立 D-Bus 下的 GTK 界面测试，不依赖宿主机外网或默认路由）：

```sh
./work/run-tests.sh
```

测试机需要 `xvfb`、`xauth` 和 `dbus-run-session`。

## 第三方组件与许可证

- 代理内核与二维码识别：[内核来源与许可证](outputs/ferry/runtime/来源.md)
- 品牌标志：[品牌标志出处](outputs/ferry/brand/SOURCES.md)
