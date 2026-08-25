#!/usr/bin/env python3
"""CF 优选 IP：从本机测 Cloudflare 边缘 IP 的延迟和速度，选出最快的，生成优选版 Clash YAML。

用法:
  python3 cf_best_ip.py                          # 测速并打印排行
  python3 cf_best_ip.py --yaml config/idxui-vless.yaml   # 测速 + 生成 *-cfip.yaml

前提: Clash 里已加 CF 网段 DIRECT 规则（否则测的是 代理节点→CF 的速度，结果无意义，
脚本会尝试检测这种污染并告警）。
"""
import argparse
import concurrent.futures
import ipaddress
import pathlib
import random
import re
import socket
import ssl
import statistics
import subprocess
import sys
import time
import urllib.request

# 2026-08 的官方列表快照，网络拉取失败时兜底 (https://www.cloudflare.com/ips-v4)
FALLBACK_RANGES = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
]
SPEED_HOST = "speed.cloudflare.com"
SPEED_PATH = "/__down?bytes=50000000"

# macOS IP_BOUND_IF：强制 socket 走指定物理网卡，绕开 TUN。
# 没有它的话，测量结果取决于「当前激活的是哪个 Clash 配置」——挂着代理时
# 测到的是 代理→CF 的链路，完全不是我们要的本机→CF。绑定后与代理状态无关。
IP_BOUND_IF = 25


def default_interface():
    """默认路由的物理网卡名（en0 等）。拿不到就返回 None（退化为不绑定）。"""
    try:
        out = subprocess.run(["route", "-n", "get", "default"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"interface:\s*(\S+)", out)
        if m and not m.group(1).startswith("utun"):
            return m.group(1)
    except Exception:
        pass
    return None


_IFINDEX = None


def bind_to_iface(sock):
    """把 socket 绑到物理网卡。绑不了就静默跳过（Linux/权限异常时仍可运行）。"""
    global _IFINDEX
    if _IFINDEX is None:
        name = default_interface()
        try:
            _IFINDEX = socket.if_nametoindex(name) if name else 0
        except OSError:
            _IFINDEX = 0
    if _IFINDEX:
        try:
            sock.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, _IFINDEX)
        except OSError:
            pass


def connect_direct(ip, port=443, timeout=4.0):
    """建一条绕开 TUN 的 TCP 连接。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bind_to_iface(sock)
    sock.settimeout(timeout)
    sock.connect((ip, port))
    return sock


def fetch_ranges():
    try:
        with urllib.request.urlopen("https://www.cloudflare.com/ips-v4", timeout=10) as r:
            ranges = [l.strip() for l in r.read().decode().splitlines() if l.strip()]
            if ranges:
                return ranges
    except Exception as exc:
        print(f"拉取官方网段失败（{exc}），使用内置快照", file=sys.stderr)
    return FALLBACK_RANGES


def sample_ips(ranges, per_slash16=6, seed=None):
    rng = random.Random(seed)
    ips = []
    for cidr in ranges:
        net = ipaddress.ip_network(cidr)
        # 大段按 /16 拆开采样，保证 colo 覆盖面
        subnets = list(net.subnets(new_prefix=16)) if net.prefixlen < 16 else [net]
        for sub in subnets:
            hosts = int(sub.num_addresses)
            for _ in range(per_slash16):
                ips.append(str(sub[rng.randrange(1, hosts - 1)]))
    rng.shuffle(ips)
    return ips


def probe_latency(ip, port=443, attempts=3, timeout=2.5):
    """TLS 握手延迟（端到端真实值）。两个必须点：
    1. 不能用纯 TCP connect 计时——开 TUN 时三次握手被本地伪造成 ~1ms，完全失真；
       TLS 握手是端到端的，TUN 骗不了。
    2. 必须绑物理网卡，否则测的是「当前代理节点→CF」而不是「本机→CF」。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    rtts = []
    for _ in range(attempts):
        start = time.monotonic()
        try:
            raw = connect_direct(ip, port, timeout)
            tls = ctx.wrap_socket(raw, server_hostname=SPEED_HOST)
            rtts.append((time.monotonic() - start) * 1000)
            tls.close()
        except OSError:
            pass
    if not rtts:
        return None
    return {"ip": ip, "rtt": statistics.median(rtts), "loss": 1 - len(rtts) / attempts}


# 旧名保留，避免外部调用断掉
tcp_ping = probe_latency


def http_speed(ip, seconds=6.0):
    """连到指定 IP，SNI/Host 用 speed.cloudflare.com，测下载吞吐 (Mbps)，并取 colo。"""
    ctx = ssl.create_default_context()
    try:
        raw = connect_direct(ip, 443, timeout=4)
        tls = ctx.wrap_socket(raw, server_hostname=SPEED_HOST)
        tls.settimeout(4)
        req = (f"GET {SPEED_PATH} HTTP/1.1\r\nHost: {SPEED_HOST}\r\n"
               "User-Agent: cf-best-ip\r\nConnection: close\r\n\r\n")
        tls.sendall(req.encode())
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = tls.recv(4096)
            if not chunk:
                return None, None
            header += chunk
        head, _, body = header.partition(b"\r\n\r\n")
        if b" 200 " not in head.split(b"\r\n", 1)[0]:
            return None, None
        colo_m = re.search(rb"cf-ray: \w+-(\w+)", head, re.I)
        colo = colo_m.group(1).decode() if colo_m else "?"
        total = len(body)
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            try:
                chunk = tls.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            total += len(chunk)
        elapsed = time.monotonic() - start
        tls.close()
        if elapsed <= 0.5:
            return None, colo
        return total * 8 / elapsed / 1e6, colo
    except OSError:
        return None, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=400, help="第一阶段延迟采样 IP 数")
    parser.add_argument("--top", type=int, default=8, help="进入第二阶段测速的 IP 数")
    parser.add_argument("--yaml", help="Clash YAML 路径；生成 server 替换为优选 IP 的 *-cfip.yaml")
    parser.add_argument("--seed", type=int, default=None, help="采样随机种子（复现用）")
    args = parser.parse_args()

    print(f"== 阶段 1/2: TLS 握手延迟扫描 (绑定网卡 {default_interface() or '未绑定'}) ==", file=sys.stderr)
    ips = sample_ips(fetch_ranges(), seed=args.seed)[: args.samples]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=100) as pool:
        for res in pool.map(tcp_ping, ips):
            if res:
                results.append(res)
    if not results:
        raise SystemExit("没有任何 IP 可连通——检查网络，或 DIRECT 规则是否把 443 拦了")
    results.sort(key=lambda r: r["rtt"])
    reachable = len(results)

    # 污染检测：直连时不同 colo 的 RTT 应有明显差异；全体挤在一个高值附近=走了代理
    rtts = [r["rtt"] for r in results]
    spread = statistics.pstdev(rtts)
    if statistics.median(rtts) < 30:
        print(f"⚠️  中位延迟仅 {statistics.median(rtts):.0f}ms，疑似未真正直连（网卡绑定失败？）"
              "结果可能无意义。", file=sys.stderr)
    if not default_interface():
        print("⚠️  未能识别物理网卡，测量可能穿过当前代理。", file=sys.stderr)

    print(f"可连通 {reachable}/{len(ips)}，延迟最低 {results[0]['rtt']:.0f}ms", file=sys.stderr)
    print("== 阶段 2/2: 下载测速 (逐个串行，保证公平) ==", file=sys.stderr)
    finalists = []
    for r in results[: args.top]:
        mbps, colo = http_speed(r["ip"])
        finalists.append({**r, "mbps": mbps or 0.0, "colo": colo or "?"})
        print(f"  {r['ip']:<16} rtt {r['rtt']:6.1f}ms  colo {finalists[-1]['colo']:<4} "
              f"speed {finalists[-1]['mbps']:6.1f} Mbps", file=sys.stderr)

    # 排序：先保证速度够用（看视频/交互 25Mbps 足矣），够用的里挑延迟最低的。
    # 优选的价值主要在延迟——带宽 100 vs 106Mbps 无感，握手 0.4s vs 2.5s 天差地别。
    USABLE_MBPS = 25.0
    finalists.sort(key=lambda f: (0 if f["mbps"] >= USABLE_MBPS else 1, f["rtt"]))
    best = finalists[0]
    print("\n=== 优选结果 (速度达标者按延迟排序) ===")
    print(f"{'IP':<16} {'RTT':>8} {'colo':>5} {'速度':>10}")
    for f in finalists:
        mark = "  <== 最优" if f is best else ""
        print(f"{f['ip']:<16} {f['rtt']:7.1f}ms {f['colo']:>5} {f['mbps']:8.1f} Mbps{mark}")

    if args.yaml:
        src = pathlib.Path(args.yaml)
        text = src.read_text()
        m = re.search(r"^(\s*server:\s*)(\S+)\s*$", text, re.M)
        if not m:
            raise SystemExit(f"{src} 里没找到 server: 字段")
        out = src.with_name(src.stem + "-cfip" + src.suffix)
        out.write_text(text.replace(m.group(0), f"{m.group(1)}{best['ip']}", 1))
        print(f"\n已生成优选版: {out}")
        print(f"  server: {m.group(2)} -> {best['ip']} (servername/Host 保持域名不变，TLS 校验不受影响)")


if __name__ == "__main__":
    main()
