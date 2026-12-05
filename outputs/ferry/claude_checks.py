"""Claude network and browser diagnostics, separate from route scoring."""
import hashlib
import json
import time

import browser_check
import coffee_check
import probe

HOUR = 3600


def upgrade_cached_labels(data):
    """Update display text in a decoded report, keeping observations and timestamps."""
    if not data or data.get("label_version") == 1:
        return data
    labels = {
        "Net.Coffee 汇总服务状态（各线路共享）": "Claude 服务状态（各线路共享）",
        "网页已显示（不留存原值）": "已检出（仅记录可用性）",
        "网页未能获取": "未能读取",
        "网站未给出可确认的信任分": "未取得出口信任参考分",
        "网站未给出信任分": "未取得出口信任参考分",
        "CZGPT 未在时限内返回已完成的评分与逐项结果": "浏览器环境检测超时，未取得完整评分与分项结果",
        "CZGPT 浏览器环境检测未完成": "本机浏览器环境检测未完成",
        "选中线路的 Net.Coffee 网页检测未完成": "所选线路的网络环境检测未完成",
        "该线路的 Net.Coffee 网页检测未完成": "所选线路的网络环境检测未完成",
        "Net.Coffee 桌面网页检测未完成": "桌面默认网络检测未完成",
    }
    notes = {
        "出口地区来自目标的 Cloudflare trace。IP 信誉、ASN、DNS、WebRTC 和设备指纹见原网页的浏览器检测。": "分别测量三个目标的出口地区、地址族与响应时间。",
        "Net.Coffee 通过指定线路加载。DNS 和 WebRTC 按临时 Chrome/Chromium 实际网络行为测试，可能使用其他出口。": "通过所选线路检测出口。临时浏览器的 DNS 和 WebRTC 流量可能使用其他出口。",
        "来自 Net.Coffee 网页的第三方判断。DNS 和 WebRTC 来自此次临时 Chrome/Chromium 的实际联网环境；出口可能受浏览器代理和 Clash 分流规则影响。": "使用本机临时浏览器的桌面默认网络。DNS 和 WebRTC 的出口受浏览器代理和 Clash 分流规则影响。",
        "测量本机临时 Chrome/Chromium 配置。日常浏览器的语言、扩展和设置可能不同。评分由第三方网站提供。": browser_check.NOTE,
    }
    reports = [*data.get("routes",{}).values(), *data.get("route_pages",{}).values(),
               data.get("browser"), data.get("browser_network")]
    for record in reports:
        if not isinstance(record,dict):
            continue
        if "note" in record:
            record["note"] = notes.get(record["note"],record["note"])
        if "summary" in record:
            old = record["summary"]
            record["summary"] = labels.get(old,old).replace("网站信任分 ","出口信任参考分 ").replace("环境风险 ","环境风险参考分 ")
        for item in record.get("items",[]):
            for key in ("label","value"):
                if isinstance(item.get(key),str):
                    item[key] = labels.get(item[key],item[key])
    data["label_version"] = 1
    return data


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str).encode()).hexdigest()


def failure(message, detail=""):
    return {"status":"unavailable","checked":time.time(),"summary":message,
            "items":[],"note":detail}


def attempt(fn, message):
    try:
        result = fn()
        if isinstance(result,dict) and "status" in result and "summary" in result:
            return result
        return failure(message,"未收到结构化结果")
    except Exception as exc:
        # Exception strings can contain request URLs, addresses or proxy credentials.
        return failure(message,type(exc).__name__)


def due(result, interval):
    return time.time() - result.get("checked",0) >= interval


def collect(inventory, names, previous, *, publish, stage, guard, refresh=False, detail=False):
    context = fingerprint((inventory.profile_id,inventory.group,inventory.uplink))
    data = dict(previous) if previous.get("context") == context else {}
    data.pop("issue",None)
    signatures = {name:fingerprint(config) for name,config in inventory.nodes.items()}
    keep = {n for n in signatures if signatures[n] == data.get("signatures",{}).get(n)}
    routes = {k:v for k,v in data.get("routes",{}).items() if k in keep}
    pages = {k:v for k,v in data.get("route_pages",{}).items() if k in keep}
    data.update(context=context,signatures=signatures,routes=routes,route_pages=pages)

    def commit():
        guard()
        data["updated"] = time.time()
        publish(data)

    guard()
    began = time.time()
    page_names = set(names) if detail else {
        n for n in names if n == inventory.current and (refresh or due(pages.get(n,{}),HOUR))
    }
    needed = [n for n in names if n in page_names or refresh or due(routes.get(n,{}),HOUR)]
    stage("检测线路出口",0,len(needed))
    done = 0
    def check(name, port, token):
        row = attempt(lambda: coffee_check.check(port,token),"线路出口检测未完成")
        if name in page_names:
            page = attempt(lambda: browser_check.check_network(port=port,token=token),
                           "所选线路的网络环境检测未完成")
            return row,page
        return row,None

    def record(name,result):
        nonlocal done
        guard()
        if isinstance(result,tuple):
            row,page = result
        else:
            row,page = result,None
        routes[name] = row
        if page:
            pages[name] = page
        elif name in page_names:
            pages[name] = failure("该线路的隔离浏览器检测未完成")
        done += 1
        stage("检测线路出口",done,len(needed))
        commit()

    if needed:
        nodes = {n:inventory.nodes[n] for n in needed}
        try:
            probe.inspect_routes(nodes,resolve=inventory.resolve,interface=inventory.uplink,check=check,record=record,
                                 **({"engine":"sing-box"} if getattr(inventory,"engine",None) == "sing-box" else {}))
        except (RuntimeError,OSError,ValueError) as exc:
            guard()
            for n in needed:
                if n not in routes or routes[n].get("checked",0) < began:
                    routes[n] = failure("线路出口检测未完成",type(exc).__name__)
                if n in page_names and pages.get(n,{}).get("checked",0) < began:
                    pages[n] = failure("所选线路的网络环境检测未完成",type(exc).__name__)
            commit()

    guard()
    if refresh or due(data.get("browser",{}),6*HOUR):
        stage("检测本机浏览器环境",0,1)
        data["browser"] = attempt(browser_check.check,"本机浏览器环境检测未完成")
        commit()
    guard()
    # Page measurements here follow the desktop route, independently of candidate probes.
    if refresh or data.get("desktop_choice") != inventory.current or due(data.get("browser_network",{}),HOUR):
        stage("检测桌面默认网络",0,1)
        data["browser_network"] = attempt(browser_check.check_network,"桌面默认网络检测未完成")
        data["desktop_choice"] = inventory.current
        commit()
    commit()
    return data
