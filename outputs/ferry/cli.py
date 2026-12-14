"""Command-line interface and status summary for Ferry."""
import argparse
import subprocess
import sys
import time

import control
import platform_ops
import ranking
import storage
import subscription
from targets import PRESETS, slot_values


def status(all_rows=False, preset=None):
    target = preset or storage.get_preset()
    r = storage.read_report(target)
    print(f"检测目标  {PRESETS[target].title}    {'定时检测' if storage.scheduled_enabled() else '手动检测'}")
    job = storage.progress()
    if job:
        job_title = PRESETS[job.get("preset", "gemini")].title
        print(f"{job_title}  {job['phase']}  {job['done']}/{job['total']}")
    err = storage.read_json("error.json")
    if err and err.get("preset", "gemini") == target:
        print("最近一次检测未完成：", err.get("message"))
    if subscription.enabled():
        if r.get("standby") and time.time() - r.get("checked", 0) <= ranking.PAIR_GAP_SECONDS:
            print("最近复核的备线 ", r["standby"])
        print(f"线路来源  导入的订阅    本地代理  127.0.0.1:{subscription.proxy_port()}")
    if not r.get("checked"):
        print("此目标尚无检测记录。")
        return
    current = next((row for row in r["table"] if row["name"] == r["current"]), None)
    current_status = f"（{storage.row_status(current)}）" if current else ""
    print(f"上次检测时的线路  {r['current']}{current_status}    检测后自动换线  {'关闭' if storage.paused() else '开启'}")
    print(f"最近全检  {storage.change_time(r['last_full'])}    可测线路  {r['line_count']}    {r['reason']}")
    if target == "claude" and r.get("claude_checks"):
        info = r["claude_checks"]
        print("已检测线路出口", len(info.get("routes", {})), "条")
        page = info.get("route_pages", {}).get(r["current"], {})
        print("当前线路", page.get("summary", "尚未补测"))
        for key, label in (("browser_network", "桌面默认网络"), ("browser", "本机浏览器")):
            print(label, info.get(key, {}).get("summary", "尚未检测"))
    left, right = PRESETS[target].labels
    for row in r["table"] if all_rows else r["table"][:8]:
        fmt = lambda value: "—" if value is None else f"{value:.2f}s"
        rate = "—" if row["rate"] is None else f"{row['rate']:.0%}"
        pair = slot_values(row) or (None, None)
        print(f"{row['name']}   {storage.row_status(row)}   双端成功 {rate} / {row['samples']} 轮   "
              f"{left} P90 {fmt(pair[0])}   {right} P90 {fmt(pair[1])}")


def main(routes):
    parser = argparse.ArgumentParser(description="按选定的 AI 服务检测并优选线路。")

    # Keep the original selector key for older scripts, saved selections and reports.
    def preset_id(name):
        return "openai" if name == "gpt" else name

    preset_arg = dict(type=preset_id, choices=PRESETS, metavar="{gemini,claude,gpt}")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("subscription", help="管理独立代理的线路订阅")
    p.add_argument("action", choices=("import", "import-file", "import-qr", "import-clash", "refresh", "remove", "status"), default="status", nargs="?")
    p.add_argument("--file", help="本地 YAML 文件或二维码图片")
    p.add_argument("--name", help="添加时填写备注，更新或移除时指定订阅名称")
    p.add_argument("--all", action="store_true", help="import-clash 时导入本机所有远程订阅")
    p = sub.add_parser("desktop", help="Linux / Windows 系统代理与非大陆流量分流")
    p.add_argument("action", choices=("status", "on", "off", "follow", "guard", "sync-launchers", "restart-client", "takeover"))
    p.add_argument("--preset", **preset_arg)
    p.add_argument("--client", choices=("codex", "antigravity", "claude", "vscode", "cursor"),
                   help="restart-client 时指定要带代理重启的桌面客户端")
    p = sub.add_parser("core", help="独立代理双内核复测与切换")
    p.add_argument("action", choices=("status", "compare", "use", "restore"))
    p.add_argument("--preset", **preset_arg)
    p.add_argument("--node", help="指定订阅内的节点")
    p = sub.add_parser("gui", help="打开桌面窗口")
    p.add_argument("--qt", action="store_true", help="使用 PySide6 (Qt6) 桌面界面")
    p = sub.add_parser("update", help="检查或升级 Linux 用户安装版 Ferry")
    p.add_argument("--apply", action="store_true", help="下载并通过 SHA-256 校验后原地升级")
    p = sub.add_parser("uninstall", help="卸载 Linux 用户目录安装版 Ferry")
    p.add_argument("--purge", action="store_true", help="同时删除订阅与统计状态目录")
    sub.add_parser("watch-faults", help="在启用定时检测时监听 Antigravity 连接故障")
    p = sub.add_parser("status", help="查看实测排名")
    p.add_argument("--all", action="store_true")
    p.add_argument("--preset", **preset_arg)
    p = sub.add_parser("check", help="立即检测所有线路")
    p.add_argument("--observe", action="store_true", help="只测不切")
    p.add_argument("--preset", **preset_arg)
    p = sub.add_parser("target", help="查看或切换检测目标")
    p.add_argument("preset", nargs="?", **preset_arg)
    p = sub.add_parser("schedule", help="查看、开启或关闭定时检测")
    p.add_argument("setting", nargs="?", choices=("on", "off"))
    p = sub.add_parser("claude-check", help="复测指定线路的出口、DNS、WebRTC 及本机浏览器环境")
    p.add_argument("--node", help="Clash 中的完整线路名，默认使用当前线路")
    for cmd, help_ in (("pause", "仅检测，暂停自动切换线路"), ("resume", "允许检测后自动优选线路"),
                       ("tick", "执行一次已启用的定时检测"), ("worker", "处理手动检测请求")):
        sub.add_parser(cmd, help=help_)
    args = parser.parse_args()
    if args.command == "desktop":
        if bool(args.preset) != (args.action == "follow"):
            parser.error("desktop follow 需要用 --preset 指定 AI 线路")
        if bool(args.client) != (args.action == "restart-client"):
            parser.error("desktop restart-client 需要用 --client 指定桌面客户端")
        try:
            target = args.client if args.action == "restart-client" else args.preset
            print(routes.desktop_operation(args.action, target))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err, RuntimeError) else "桌面代理操作失败。", file=sys.stderr)
            return 1
        return
    if args.command == "core":
        if args.action == "status":
            print(subscription.engine_state()["name"] if subscription.enabled() else "尚未启用独立代理")
            return
        try:
            print(routes.core_operation(args.action, args.preset or routes.get_preset(), args.node))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err, RuntimeError) else "内核操作失败。", file=sys.stderr)
            return 1
        return
    if args.command == "subscription":
        if bool(args.file) != (args.action in ("import-file", "import-qr")):
            parser.error("import-file 和 import-qr 需要使用 --file 指定文件")
        if args.all and (args.action != "import-clash" or args.name):
            parser.error("订阅的 --all 仅用于 import-clash，不能与 --name 同用")
        if args.action == "status":
            doc = subscription.load()
            if doc:
                excluded_count = len(doc.get("excluded", {}))
                suffix = f"（已自动暂停 {excluded_count} 份）" if excluded_count else ""
                print(f"{len(doc['sources'])} 份订阅{suffix} · {len(doc['nodes'])} 条线路 · 127.0.0.1:{subscription.proxy_port()}")
                for src in doc["sources"]:
                    extras = [part for part in (subscription.source_status_note(doc, src),
                                                subscription.refresh_warning(src)) if part]
                    print(f"{src['label']}　{len(src['nodes'])} 条　更新于 {routes.change_time(src['updated'])}"
                          + (" · " + " · ".join(extras) if extras else ""))
            else:
                print(control.source_prompt())
            return
        try:
            url = args.file
            if args.action == "import":
                import getpass
                url = getpass.getpass("订阅链接：") if sys.stdin.isatty() else sys.stdin.readline().strip()
            if args.all:
                sources = control.clash_sources()
                if not sources:
                    raise control.ControlError("本机 Clash 没有可导入的远程订阅。")
                print(routes.change_source("import-clash-list", [s.key for s in sources]))
            else:
                print(routes.change_source(args.action, url, args.name))
        except (control.ControlError, ValueError, OSError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err, control.ControlError) else "订阅操作未完成。", file=sys.stderr)
            return 1
        return
    if args.command == "watch-faults":
        return routes.watch_faults()
    if args.command == "gui":
        if platform_ops.IS_WINDOWS or getattr(args, "qt", False):
            import qt_app
            return qt_app.show()
        import window
        return window.show()
    if args.command == "update":
        if platform_ops.IS_WINDOWS:
            print("Windows 版本请在桌面端「设置 → 检查更新」中升级。", file=sys.stderr)
            return 1
        import linux_updater
        try:
            info = linux_updater.check_for_update(record=True)
            if not info.get("has_update"):
                print(f"当前已是最新版本 v{info['current']}。")
                return 0
            print(f"发现新版本：v{info['current']} -> v{info['latest']}  ({info['url']})")
            if not args.apply:
                if info.get("can_self_update"):
                    print("运行 `ferry update --apply` 可自动校验并升级。")
                else:
                    print("当前为系统安装版，请前往 Release 页面下载新版 .deb 升级。")
                return 0
            archive = linux_updater.download_and_verify(info)
            linux_updater.apply_update(info, archive)
            print(f"已升级到 v{info['latest']}。")
            return 0
        except linux_updater.UpdateError as err:
            print(str(err), file=sys.stderr)
            return 1
    if args.command == "uninstall":
        if platform_ops.IS_WINDOWS:
            print("Windows 版本请在系统「设置 → 应用」中卸载 Ferry。", file=sys.stderr)
            return 1
        script = platform_ops.resource_dir() / "uninstall.sh"
        if not script.is_file():
            print("未找到用户目录卸载脚本（如通过 .deb 安装请使用 `sudo apt remove ferry`）。", file=sys.stderr)
            return 1
        cmd = ["/bin/sh", str(script)] + (["--purge"] if args.purge else [])
        return subprocess.run(cmd).returncode
    if args.command == "target":
        if args.preset:
            routes.select_preset(args.preset)
        print("当前检测目标", PRESETS[routes.get_preset()].title)
        return
    if args.command == "claude-check":
        return 0 if routes.check_one_claude(args.node) else 2
    if args.command == "schedule":
        try:
            if args.setting:
                routes.set_scheduled(args.setting == "on")
        except RuntimeError as err:
            print(err, file=sys.stderr)
            return 1
        print("定时检测已开启。" if routes.scheduled_enabled() else "手动检测。")
        return
    if args.command in ("pause", "resume"):
        routes.set_paused(args.command == "pause")
        print("检测后将保留当前线路。" if routes.paused() else "已允许检测后自动优选线路。")
        return
    if args.command in ("check", "tick", "worker"):
        target = getattr(args, "preset", None)
        observe = getattr(args, "observe", False)
        if target and target != routes.get_preset() and not observe:
            parser.error("单次检测其他目标需要 --observe；要切换自动优选目标，请用 target")
        try:
            ran = routes.run_scan(force=args.command == "check", observe=observe, preset=target,
                                  wait=args.command == "worker", scheduled=args.command == "tick")
            return 0 if ran or args.command == "tick" else 2
        except (control.ControlError, RuntimeError, OSError, ValueError) as err:
            print("检测未完成：", routes.read_json("error.json").get("message", type(err).__name__), file=sys.stderr)
            return 1
    else:
        routes.status(getattr(args, "all", False), getattr(args, "preset", None))
