#!/usr/bin/env python3
"""CF 优选 IP 自动维护：体检 -> 必要时重扫 -> 更新配置 -> 热重载 -> 通知。

由 launchd 每天晚高峰调用。设计原则：
- 平时只做几秒钟的体检，健康就退出，不打扰网络；
- 只有当前 IP 劣化（或距上次全扫超过 N 天）才真正扫描；
- 换 IP 前必须过 mihomo 配置校验，换完立刻复测，不合格自动回滚；
- 所有测量绑物理网卡，与当前挂哪个节点无关（见 cf_best_ip.probe_latency）。

用法:
  python3 cf_auto_optimize.py            # 正常执行（launchd 用这个）
  python3 cf_auto_optimize.py --force    # 忽略体检结果，强制全扫
  python3 cf_auto_optimize.py --dry-run  # 只测量与判断，不改任何文件
"""
import argparse
import concurrent.futures
import datetime
import json
import pathlib
import re
import shutil
import socket
import statistics
import subprocess
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cf_best_ip import (bind_to_iface, default_interface, fetch_ranges, http_speed,
                        probe_latency, sample_ips)

HOME = pathlib.Path.home()
VERGE_DIR = HOME / "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev"
VERGE_CORE = pathlib.Path("/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo")
VERGE_SOCK = "/tmp/verge/verge-mihomo.sock"
LOCAL_YAMLS = [HOME / "code/config/idxui-vless-cfip.yaml"]
STATE_FILE = HOME / "code/config/.cf-optimize-state.json"
LOG_FILE = HOME / "code/logs/cf-optimize.log"

NODE_NAME = "IDXUI-VLESS-WS-TLS"   # 要维护的节点名
HEALTH_MS = 1000.0                 # 劣化线。实测正常波动 420~660ms，故障时 2400ms+，
                                   # 取 1000ms 既躲开晚高峰噪声又能抓住真故障
RESCAN_DAYS = 14                   # 就算一直健康，也每隔这么久重扫一次防路由漂移
IMPROVE_RATIO = 0.85               # 新 IP 至少要比当前快 15% 才值得换，避免反复横跳
PER_SUBNET = 20                    # 每个 /16 采样数（实测直连仅约 1/3 可通，要采够）
TOP_N = 8                          # 进入测速复核的候选数（低延迟但零吞吐的要淘汰）
USABLE_MBPS = 25.0                 # 速度达标线，达标者按延迟排序


def log(msg):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 512_000:
            LOG_FILE.rename(LOG_FILE.with_suffix(".log.1"))
        with LOG_FILE.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def notify(title, message):
    """macOS 通知。失败不影响主流程。"""
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification {json.dumps(message)} with title {json.dumps(title)}'],
            capture_output=True, timeout=10)
    except Exception:
        pass


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    except OSError as exc:
        log(f"写入状态文件失败: {exc}")


def find_verge_profile():
    """Verge 里包含目标节点的 profile 文件，以及它是不是当前激活的那个。"""
    profiles = VERGE_DIR / "profiles"
    if not profiles.is_dir():
        return None, False
    current = ""
    try:
        m = re.search(r"^current:\s*(\S+)", (VERGE_DIR / "profiles.yaml").read_text(), re.M)
        current = m.group(1).strip('"\'') if m else ""
    except OSError:
        pass
    for path in profiles.glob("*.yaml"):
        try:
            if NODE_NAME in path.read_text():
                return path, path.stem == current
        except OSError:
            continue
    return None, False


SERVER_RE = re.compile(r"^(\s*server:\s*)(\S+)\s*$", re.M)


def read_server(path):
    try:
        m = SERVER_RE.search(path.read_text())
        return m.group(2) if m else None
    except OSError:
        return None


def write_server(path, new_ip):
    """把 server 字段换成新 IP，返回是否改动。"""
    try:
        text = path.read_text()
    except OSError:
        return False
    m = SERVER_RE.search(text)
    if not m or m.group(2) == new_ip:
        return False
    path.write_text(text[:m.start()] + f"{m.group(1)}{new_ip}" + text[m.end():])
    return True


FAKE_IP_PREFIX = "198.18."   # mihomo fake-ip 默认段，系统解析器在 TUN 下会返回这个
DNS_SERVERS = ["223.5.5.5", "119.29.29.29"]


def dns_query_direct(host, server, timeout=3.0):
    """绕开系统解析器直接问公共 DNS（UDP），拿真实 A 记录。
    必须这么做：开 TUN 时系统解析返回的是 198.18.x.x fake-ip，拿去测速毫无意义。"""
    qname = b"".join(bytes([len(p)]) + p.encode() for p in host.split(".")) + b"\x00"
    packet = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x01\x00\x01"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        bind_to_iface(sock)
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(1024)
    except OSError:
        return None
    finally:
        sock.close()
    if len(data) < 12:
        return None
    ancount = int.from_bytes(data[6:8], "big")
    pos = 12 + len(qname) + 4          # 跳过 header 和 question
    for _ in range(ancount):
        if pos + 12 > len(data):
            break
        pos += 2 if data[pos] & 0xC0 else len(qname)   # name 可能是压缩指针
        rtype = int.from_bytes(data[pos:pos + 2], "big")
        rdlen = int.from_bytes(data[pos + 8:pos + 10], "big")
        rdata = data[pos + 10:pos + 10 + rdlen]
        if rtype == 1 and rdlen == 4:                  # A 记录
            return ".".join(str(b) for b in rdata)
        pos += 10 + rdlen
    return None


def resolve_to_ip(host):
    """server 字段可能是域名，转成真实 IP 以便体检（自动识别并绕开 fake-ip）。"""
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass
    for server in DNS_SERVERS:
        ip = dns_query_direct(host, server)
        if ip and not ip.startswith(FAKE_IP_PREFIX):
            return ip
    try:      # 兜底：系统解析（没开 TUN 时它就是对的）
        ip = socket.getaddrinfo(host, 443, socket.AF_INET)[0][4][0]
        return None if ip.startswith(FAKE_IP_PREFIX) else ip
    except (socket.gaierror, IndexError):
        return None


def measure(ip, attempts=5):
    res = probe_latency(ip, attempts=attempts)
    return res["rtt"] if res else None


def validate_config(path):
    """用 mihomo 自带校验器验配置，避免把坏配置推上去。"""
    if not VERGE_CORE.exists():
        return True, "核心不存在，跳过校验"
    try:
        proc = subprocess.run([str(VERGE_CORE), "-t", "-d", str(VERGE_DIR), "-f", str(path)],
                              capture_output=True, text=True, timeout=60)
        return proc.returncode == 0, (proc.stdout + proc.stderr).strip().splitlines()[-1:]
    except Exception as exc:
        return False, str(exc)


def reload_core():
    """让运行中的 mihomo 重新加载运行时配置。"""
    runtime = VERGE_DIR / "clash-verge.yaml"
    ok, detail = validate_config(runtime)
    if not ok:
        log(f"运行时配置校验失败，放弃热重载: {detail}")
        return False
    payload = json.dumps({"path": str(runtime), "force": True}).encode()
    try:
        # urllib 不支持 unix socket，用 curl
        proc = subprocess.run(
            ["curl", "-s", "--unix-socket", VERGE_SOCK, "-X", "PUT",
             "-H", "Content-Type: application/json", "-d", payload.decode(),
             "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "20",
             "http://localhost/configs"],
            capture_output=True, text=True, timeout=30)
        code = proc.stdout.strip()
        if code in ("204", "200"):
            return True
        log(f"热重载返回 HTTP {code or '无响应'}（Clash 可能没运行）")
    except Exception as exc:
        log(f"热重载失败: {exc}")
    return False


def scan_best():
    """全网段扫描，返回按「速度达标者延迟最低」排序的候选列表。"""
    iface = default_interface()
    log(f"开始扫描（绑定网卡 {iface or '未识别，结果可能失真'}）")
    ips = sample_ips(fetch_ranges(), per_slash16=PER_SUBNET)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=100) as pool:
        for res in pool.map(probe_latency, ips):
            if res:
                results.append(res)
    if not results:
        log("扫描没有任何可连通 IP")
        return []
    results.sort(key=lambda r: r["rtt"])
    log(f"可连通 {len(results)}/{len(ips)}，最低 {results[0]['rtt']:.0f}ms，"
        f"中位 {statistics.median([r['rtt'] for r in results]):.0f}ms")

    finalists = []
    for r in results[:TOP_N]:
        mbps, colo = http_speed(r["ip"], seconds=4.0)
        finalists.append({**r, "mbps": mbps or 0.0, "colo": colo or "?"})
        log(f"  候选 {r['ip']:<16} {r['rtt']:6.0f}ms  {finalists[-1]['colo']:<4} "
            f"{finalists[-1]['mbps']:6.1f} Mbps")
    finalists.sort(key=lambda f: (0 if f["mbps"] >= USABLE_MBPS else 1, f["rtt"]))
    return finalists


def apply_ip(new_ip, profile, is_active, dry_run):
    """把新 IP 写进本地 YAML 和 Verge profile，必要时热重载。"""
    if dry_run:
        log(f"[dry-run] 本应把 server 换成 {new_ip}")
        return True
    changed = []
    for path in LOCAL_YAMLS:
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
            if write_server(path, new_ip):
                changed.append(path.name)
    if profile:
        backup = profile.with_suffix(".yaml.bak")
        shutil.copy2(profile, backup)
        if write_server(profile, new_ip):
            changed.append(f"Verge/{profile.name}")
            ok, detail = validate_config(profile)
            if not ok:
                shutil.copy2(backup, profile)
                log(f"新配置校验失败，已回滚: {detail}")
                return False
    log(f"已更新: {', '.join(changed) if changed else '无文件变化'}")

    if is_active and profile:
        runtime = VERGE_DIR / "clash-verge.yaml"
        if runtime.exists():
            shutil.copy2(runtime, runtime.with_suffix(".yaml.bak"))
            write_server(runtime, new_ip)
            if reload_core():
                log("Clash 已热重载，新 IP 立即生效")
            else:
                log("热重载未成功，下次在 Verge 里切换该配置即可生效")
    else:
        log("该配置当前未激活，切回去时自动使用新 IP")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="忽略体检结果强制全扫")
    parser.add_argument("--dry-run", action="store_true", help="只测量判断，不改文件")
    args = parser.parse_args()

    state = load_state()
    profile, is_active = find_verge_profile()
    source = profile or next((p for p in LOCAL_YAMLS if p.exists()), None)
    if not source:
        log("找不到目标配置（Verge profile 和本地 YAML 都没有），退出")
        return 1

    server = read_server(source)
    current_ip = resolve_to_ip(server) if server else None
    if not current_ip:
        log(f"无法确定当前 server（读到 {server!r}），退出")
        return 1

    log(f"体检 {NODE_NAME}: 当前 server={server}"
        + (f" -> {current_ip}" if current_ip != server else "")
        + f"，配置来源 {'Verge profile' if profile else '本地 YAML'}"
        + f"，{'已激活' if is_active else '未激活'}")

    current_rtt = measure(current_ip)
    if current_rtt is None:
        log("当前 IP 完全连不通，直接进入重扫")
        current_rtt = float("inf")
    else:
        log(f"当前 IP 握手延迟 {current_rtt:.0f}ms（劣化线 {HEALTH_MS:.0f}ms）")

    last_scan = state.get("last_full_scan")
    stale = True
    if last_scan and not args.force:
        try:
            age = datetime.datetime.now() - datetime.datetime.fromisoformat(last_scan)
            stale = age.days >= RESCAN_DAYS
            if not stale:
                log(f"距上次全扫 {age.days} 天（阈值 {RESCAN_DAYS} 天）")
        except ValueError:
            pass

    need_scan = args.force or current_rtt >= HEALTH_MS or stale
    if not need_scan:
        log("状态健康且扫描不过期，本次无需操作")
        if not args.dry_run:
            state["last_check"] = datetime.datetime.now().isoformat(timespec="seconds")
            state["last_rtt_ms"] = round(current_rtt)
            save_state(state)
        return 0

    reason = ("强制" if args.force else
              "当前 IP 劣化" if current_rtt >= HEALTH_MS else
              f"距上次全扫超过 {RESCAN_DAYS} 天")
    log(f"触发全扫，原因：{reason}")

    finalists = scan_best()
    if not finalists:
        log("扫描无结果，保持现状")
        return 1
    best = finalists[0]

    if best["rtt"] >= current_rtt * IMPROVE_RATIO and current_rtt != float("inf"):
        log(f"最优候选 {best['ip']} {best['rtt']:.0f}ms，相对当前 {current_rtt:.0f}ms "
            f"提升不足 {(1 - IMPROVE_RATIO) * 100:.0f}%，保持现状")
        if not args.dry_run:
            state.update(last_full_scan=datetime.datetime.now().isoformat(timespec="seconds"),
                         last_check=datetime.datetime.now().isoformat(timespec="seconds"),
                         last_rtt_ms=round(current_rtt))
            save_state(state)
        return 0

    log(f"决定切换: {current_ip} ({current_rtt:.0f}ms) -> {best['ip']} "
        f"({best['rtt']:.0f}ms, {best['colo']}, {best['mbps']:.0f}Mbps)")
    if not apply_ip(best["ip"], profile, is_active, args.dry_run):
        notify("CF 优选失败", "新 IP 校验未通过，已回滚，详见日志")
        return 1

    if not args.dry_run:
        verify = measure(best["ip"], attempts=3)
        log(f"切换后复测 {best['ip']}: {verify:.0f}ms" if verify else "切换后复测失败")
        state.update(current_ip=best["ip"],
                     last_full_scan=datetime.datetime.now().isoformat(timespec="seconds"),
                     last_check=datetime.datetime.now().isoformat(timespec="seconds"),
                     last_rtt_ms=round(verify or best["rtt"]))
        save_state(state)
        gain = (current_rtt - best["rtt"]) / current_rtt * 100 if current_rtt != float("inf") else 100
        notify("CF 优选已更新",
               f"{best['ip']} · {best['rtt']:.0f}ms（快 {gain:.0f}%）"
               + ("，已热重载生效" if is_active else "，下次切换该配置生效"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
