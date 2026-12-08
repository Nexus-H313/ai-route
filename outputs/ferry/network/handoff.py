"""Opt-in Linux transparent handoff. Run from the root-installed systemd unit."""
import contextlib
import ctypes as C
import pwd
from urllib.parse import urlsplit
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import signal
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
RUNTIME = Path("/run/ferry-network")
PROC = Path("/proc")
NATIVE = {"antigravity", "agy", "language_server", "language_server_linux_x64", "chatgpt", "codex",
          "codex-code-mode-host", "gemini", "claude-desktop", "claude"}
BROWSER = {"chrome", "chromium", "chromium-browser", "firefox", "firefox-bin", "msedge"}
NODE_CLI = re.compile(r"/(?:@google/gemini-cli|@openai/codex|@anthropic-ai/claude-code)/")


ANTIGRAVITY_BINS = {"antigravity", "agy", "language_server", "language_server_linux_x64"}


def _is_antigravity_pid(pid, proc=PROC):
    try:
        exe = Path(os.readlink(proc / str(pid) / "exe"))
        if exe.name.lower() in ANTIGRAVITY_BINS:
            return True
        return any(part.lower() == "antigravity" or part.lower().startswith("antigravity-") for part in exe.parts)
    except OSError:
        return False


def covered_apps(pids, proc=PROC):
    apps = []
    if any(_is_antigravity_pid(pid, proc) for pid in pids):
        apps.append("Antigravity")
    return apps


def read_args(path):
    with path.open("rb") as f:
        return [s.decode(errors="replace") for s in f.read(16384).split(b"\0") if s]


def clients(uid, proc=PROC):
    selected = {}
    for p in proc.iterdir():
        if not p.name.isdecimal():
            continue
        try:
            if p.stat().st_uid != uid:
                continue
            exe = Path(os.readlink(p / "exe"))
            name = exe.name.lower()
            if name in NATIVE:
                selected[int(p.name)] = "ai"
            elif name in BROWSER:
                args = read_args(p / "cmdline")
                # Chromium can open connections in the browser or network service.
                if (not any(x.startswith("--type=") for x in args)
                        or any("network.mojom.NetworkService" in x for x in args)
                        or name.startswith("firefox")):
                    selected[int(p.name)] = "browser"
            elif name in ("node", "nodejs"):
                args = read_args(p / "cmdline")
                if any(NODE_CLI.search(x) for x in args[1:4] if x.startswith("/")):
                    selected[int(p.name)] = "ai"
        except (OSError, ValueError):
            continue
    return selected


def old_port(pid, target, proc=PROC):
    """Only redirect an explicitly configured loopback proxy for this process."""
    try:
        with (proc/str(pid)/"environ").open("rb") as f:
            env=dict(pair.split(b"=",1) for pair in f.read(131072).split(b"\0") if b"=" in pair)
        for key in (b"HTTPS_PROXY",b"https_proxy",b"ALL_PROXY",b"all_proxy",b"HTTP_PROXY",b"http_proxy"):
            if env.get(key):
                url=urlsplit(env[key].decode())
                if (url.username is None and url.scheme in ("http","socks5","socks5h")
                        and url.hostname in ("127.0.0.1","localhost","::1") and url.port != target
                        and url.port and 0 < url.port < 65536):
                    return url.port
                return 0
    except (OSError, ValueError, UnicodeError):
        pass
    return 0


def _trusted_core_exe(exe_link, expected):
    """Accept exact runtime inode, or its root-owned pre-upgrade inode right after dpkg replaces the binary."""
    try:
        if os.path.samefile(exe_link, expected):
            return True
    except OSError:
        pass
    try:
        if os.readlink(exe_link) != f"{expected} (deleted)":
            return False
        st = os.stat(exe_link)
        return st.st_uid == 0 and (st.st_mode & 0o022) == 0
    except OSError:
        return False


def core_port(uid, proc=PROC):
    """Bind readiness to the real user's running Ferry core and its owned socket."""
    for p in proc.iterdir():
        if not p.name.isdecimal():
            continue
        try:
            comm = (p/"comm").read_text().strip()
            if p.stat().st_uid != uid or comm not in ("mihomo","sing-box"):
                continue
            if not (p/"cgroup").read_text().strip().endswith("/ferry-proxy.service"):
                continue
            if not _trusted_core_exe(p/"exe", "/usr/lib/ferry/runtime/" + comm):
                continue
            # Avoid following a user-controlled proc fd path beyond readlink.
            inodes = set()
            for fd in (p/"fd").iterdir():
                try:
                    dest = os.readlink(fd)
                except OSError:
                    continue
                if dest.startswith("socket:["):
                    inodes.add(dest[8:-1])
            for row in (proc/"net/tcp").read_text().splitlines()[1:]:
                cols = row.split()
                if cols[1].startswith("0100007F:") and cols[3]=="0A" and cols[9] in inodes:
                    port=int(cols[1].split(":")[1],16)
                    try:
                        with socket.create_connection(("127.0.0.1",port),timeout=.3) as client:
                            client.sendall(b"\x05\x01\x00")
                            reply = client.recv(2, socket.MSG_WAITALL)
                        if reply==b"\x05\x00":
                            return port
                    except OSError:
                        continue
        except (OSError, ValueError, KeyError):
            continue
    return None


def _load_libbpf():
    for soname in ("libbpf.so.1", "libbpf.so.0"):
        try:
            return C.CDLL(soname, use_errno=True)
        except OSError:
            continue
    raise RuntimeError("系统缺少 libbpf 运行库（需要 libbpf1 或 libbpf0）")


def _chown_tree(root, uid, gid):
    os.chown(root, uid, gid)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            try:
                os.chown(os.path.join(dirpath, name), uid, gid, follow_symlinks=False)
            except OSError:
                pass


class ProcessMarks:
    def __init__(self, uid):
        self.lib = lib = _load_libbpf()
        P,I,U = C.c_void_p,C.c_int,C.c_uint
        for name,result,args in (
            ("bpf_object__open_file",P,[C.c_char_p,P]),
            ("bpf_object__load",I,[P]),("bpf_object__close",None,[P]),
            ("bpf_object__find_map_fd_by_name",I,[P,C.c_char_p]),
            ("bpf_object__find_program_by_name",P,[P,C.c_char_p]),
            ("bpf_program__attach_cgroup",P,[P,I]),("bpf_link__destroy",I,[P]),
            ("bpf_map_update_elem",I,[I,P,P,C.c_ulonglong]),("bpf_map_delete_elem",I,[I,P])):
            f=getattr(lib,name);f.restype=result;f.argtypes=args
        self._get_error = getattr(lib, "libbpf_get_error", None)
        if self._get_error is not None:
            self._get_error.restype = C.c_long
            self._get_error.argtypes = [P]
        cg = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice")
        self.obj=lib.bpf_object__open_file(os.fsencode(HERE/"mark.bpf.o"),None)
        if self._ptr_failed(self.obj):
            raise RuntimeError("无法打开 Ferry BPF 程序")
        self.links=[]
        self.mark=0x46e60000 | (uid & 0xffff)
        self.known={}
        try:
            if lib.bpf_object__load(self.obj):raise RuntimeError("内核拒绝加载 Ferry BPF 程序")
            self.fd=lib.bpf_object__find_map_fd_by_name(self.obj,b"clients")
            if self.fd<0:raise RuntimeError("进程映射表不可用")
            d=os.open(cg,os.O_RDONLY | os.O_DIRECTORY)
            try:
                for name in (b"connect4",b"connect6",b"sendmsg4",b"sendmsg6"):
                    prog=lib.bpf_object__find_program_by_name(self.obj,name)
                    link=lib.bpf_program__attach_cgroup(prog,d) if prog else None
                    if self._ptr_failed(link):
                        raise RuntimeError("无法挂接当前用户的网络控制组")
                    self.links.append(link)
            finally:os.close(d)
        except BaseException:
            self.close()
            raise

    def _ptr_failed(self, ptr):
        if not ptr:
            return True
        return bool(self._get_error is not None and self._get_error(ptr))

    def update(self, desired):
        for pid in self.known.keys()-desired.keys():
            self.lib.bpf_map_delete_elem(self.fd,C.byref(C.c_uint32(pid)))
        for pid,entry in desired.items():
            if self.known.get(pid)==entry:continue
            role,port=entry
            val=(C.c_uint32*2)(self.mark if role=="ai" else self.mark | 0x10000,socket.htons(port))
            if self.lib.bpf_map_update_elem(self.fd,C.byref(C.c_uint32(pid)),C.byref(val),0):
                raise RuntimeError("内核进程映射更新失败")
        self.known=dict(desired)

    def close(self):
        for link in reversed(self.links):self.lib.bpf_link__destroy(link)
        self.lib.bpf_object__close(self.obj)


DOMAINS = ("gemini.google.com","antigravity.google","antigravity.google.com","accounts.google.com",
           "daily-cloudcode-pa.googleapis.com","cloudcode-pa.googleapis.com","aicode.googleapis.com",
           "generativelanguage.googleapis.com","jetski-webchannel.googleapis.com","oauth2.googleapis.com",
           "chatgpt.com","openai.com","oaistatic.com","oaiusercontent.com","claude.ai","claude.com",
           "anthropic.com","claudeusercontent.com")


def bridge_config(target, listen):
    config={"mode":"rule","log-level":"silent","allow-lan":False,"ipv6":True,
            "listeners":[{"name":f"{kind}-{ver}","type":"redir","listen":addr,"port":port,"udp":False}
                         for kind,port in zip(("ai","browser"),listen)
                         for ver,addr in ((4,"127.0.0.1"),(6,"::1"))],
            "proxies":[{"name":"FERRY","type":"socks5","server":"127.0.0.1","port":target}],
            "sniffer":{"enable":True,"parse-pure-ip":True,"override-destination":True,
                       "sniff":{"TLS":{"ports":[443]},"HTTP":{"ports":[80]}}},
            "rules":["IN-NAME,ai-4,FERRY","IN-NAME,ai-6,FERRY",*(f"DOMAIN-SUFFIX,{d},FERRY" for d in DOMAINS),"MATCH,DIRECT"]}
    config["listeners"].append({"name":"local-proxy-v6","type":"tunnel","listen":"::1","port":listen[2],
                                "network":["tcp"],"target":f"127.0.0.1:{target}","proxy":"DIRECT"})
    return config


def nft_rules(uid,mark,ports,target):
    table=f"ferry_ai_{uid}"
    return f"""add table inet {table}
delete table inet {table}
table inet {table} {{
  chain forward_app {{
    type nat hook output priority -105; policy accept;
    meta skuid != {uid} return
    meta mark {{ {mark ^ 0x04000000}, {(mark|0x10000) ^ 0x04000000} }} ip daddr 127.0.0.1 tcp dport != {target} redirect to :{target}
    meta mark {{ {mark ^ 0x04000000}, {(mark|0x10000) ^ 0x04000000} }} ip6 daddr ::1 tcp dport != {target} dnat ip6 to [::1]:{ports[2]}
    fib daddr type local return
    ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 }} return
    ip6 daddr {{ ::/128, ::1/128, fc00::/7, fe80::/10, ff00::/8 }} return
    meta mark {mark} tcp dport {{ 80, 443 }} counter redirect to :{ports[0]}
    meta mark {mark|0x10000} tcp dport {{ 80, 443 }} counter redirect to :{ports[1]}
  }}
  chain quic_fallback {{
    type filter hook output priority filter; policy accept;
    meta skuid != {uid} return
    fib daddr type local return
    ip daddr {{ 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 }} return
    ip6 daddr {{ ::/128, ::1/128, fc00::/7, fe80::/10, ff00::/8 }} return
    meta mark {{ {mark}, {mark|0x10000} }} udp dport 443 counter reject
  }}
}}
"""


def nft(script):
    subprocess.run(["/usr/sbin/nft","-f","-"],input=script,text=True,check=True,timeout=5)


def cleanup(uid):
    (RUNTIME/f"{uid}.json").unlink(missing_ok=True)
    table=f"ferry_ai_{uid}"
    if subprocess.run(["/usr/sbin/nft","list","table","inet",table],capture_output=True).returncode==0:
        nft(f"delete table inet {table}\n")


@contextlib.contextmanager
def bridge(uid,target,ports):
    # A root-owned system service runs this bridge as an unprivileged account,
    # independent of Ferry's choice of engine and of the user's writable files.
    from pwd import getpwnam
    nobody=getpwnam("nobody")
    with tempfile.TemporaryDirectory(dir=RUNTIME) as tmp:
        os.chown(tmp,nobody.pw_uid,nobody.pw_gid)
        fd=os.memfd_create("ferry-transparent",os.MFD_CLOEXEC)
        with os.fdopen(fd,"w") as conf:
            json.dump(bridge_config(target,ports),conf);conf.flush();os.lseek(fd,0,0)
            proc=subprocess.Popen(["/usr/lib/ferry/runtime/mihomo","-d",tmp,"-f",f"/proc/self/fd/{fd}"],
                                  pass_fds=(fd,),user=nobody.pw_uid,group=nobody.pw_gid,extra_groups=[],
                                  stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(40):
                    if proc.poll() is not None:raise RuntimeError("透明转发进程退出")
                    try:
                        for index,port in enumerate(ports):
                            for host in (("::1",) if index == 2 else ("127.0.0.1","::1")):
                                with socket.create_connection((host,port),timeout=.2):pass
                        break
                    except OSError:time.sleep(.1)
                else:raise RuntimeError("透明接入端口没有就绪")
                yield proc
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait()
                # Recover ownership recursively after bridge exits so root rmtree never hits EPERM.
                _chown_tree(tmp,0,0)


def run(uid):
    cleanup(uid)
    while True:
        target=core_port(uid)
        if target is None:
            time.sleep(2)
            continue
        with contextlib.ExitStack() as stack:
            with socket.socket() as p1,socket.socket() as p2,socket.socket() as p3:
                for p in (p1,p2,p3):p.bind(("127.0.0.1",0))
                ports=tuple(p.getsockname()[1] for p in (p1,p2,p3))
            proc=stack.enter_context(bridge(uid,target,ports))
            marks=ProcessMarks(uid)
            stack.callback(marks.close)
            nft(nft_rules(uid,marks.mark,ports,target))
            stack.callback(cleanup,uid)
            print("Ferry transparent handoff active",flush=True)
            while proc.poll() is None and core_port(uid)==target:
                desired={pid:(kind,old_port(pid,target)) for pid,kind in clients(uid).items()}
                status_file = RUNTIME/f"{uid}.json"
                if (desired!=marks.known or not status_file.exists()
                        or time.time()-status_file.stat().st_mtime >= 5):
                    marks.update(desired)
                    apps = covered_apps(desired.keys())
                    with tempfile.NamedTemporaryFile("w",dir=RUNTIME,delete=False) as state:
                        json.dump({"port":target,"processes":{pid: old for pid, (_,old) in desired.items()},
                                   "apps":apps},state)
                        os.fchown(state.fileno(),0,pwd.getpwuid(uid).pw_gid)
                        os.fchmod(state.fileno(),0o640)
                    os.replace(state.name,RUNTIME/f"{uid}.json")
                time.sleep(2)


if __name__=="__main__":
    action,raw=sys.argv[1:]
    uid=int(raw)
    if uid<1000 or uid==65534:raise SystemExit("需要普通用户 UID")
    if action=="cleanup":cleanup(uid)
    elif action=="watch":
        def finish(*_):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM,finish)
        run(uid)
    else:raise SystemExit(2)
