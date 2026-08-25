---
name: deploy-3xui-vless
description: "Provision a new SSH-accessible VPS with 3X-UI, VLESS, Clash Verge YAML, and a companion info JSON. Supports three profiles: Cloudflare domain automation, manually configured domain with HTTP-01 certificates, and IP-only no-domain fallback. Use when the user asks to configure a VPS from scratch, automate 3X-UI/X-UI setup, generate VLESS links or Clash YAML, or share a beginner-friendly reusable deployment workflow."
---

# Deploy 3X-UI VLESS

## Install Locations

This skill works in both Claude Code and Codex:

- Claude Code: `~/.claude/skills/deploy-3xui-vless`
- Codex: `~/.codex/skills/deploy-3xui-vless`

Commands below use `${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}`; set `SKILL_DIR` if the skill lives elsewhere.

## Profiles

Choose one profile based on what the user has:

- `cloudflare-domain`: Best option. User has a domain on Cloudflare. The script creates/updates DNS, issues a Let's Encrypt certificate with DNS-01, installs 3X-UI, creates `VLESS + WS + TLS`, and generates YAML/info files.
- `manual-domain`: User has a domain but not Cloudflare. They must manually create an A record pointing to the VPS IP first. The script issues a Let's Encrypt certificate with HTTP-01 on port `80`, then creates `VLESS + WS + TLS`.
- `ip-only`: User has only a VPS IP and no domain. The script creates VLESS over TCP without TLS. This is the easiest fallback but should be described as less standard and less suitable for long-term use.

## Quick Start

Cloudflare domain:

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile cloudflare-domain \
  --host myvps \
  --domain node.example.com \
  --zone example.com \
  --cf-source-host oldvps \
  --local-output ./config/node-vless.yaml
```

Manual domain:

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile manual-domain \
  --host myvps \
  --domain node.example.com \
  --local-output ./config/node-vless.yaml
```

IP only:

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile ip-only \
  --host myvps \
  --local-output ./config/node-vless.yaml
```

## Prerequisites

- SSH must work before running the deployer. Prefer root SSH. If the provider gives `ubuntu` plus password, first add the local public key to `ubuntu`, then use sudo to add it to `/root/.ssh/authorized_keys`.
- The cloud provider security group must allow the inbound node port, default `443`.
- For panel access from the internet, also allow TCP `2026`.
- For `manual-domain`, allow TCP `80` while issuing/renewing certificates.
- For `cloudflare-domain`, pass Cloudflare credentials via `CF_Key` and `CF_Email`, or use `--cf-source-host` to read an existing `/root/.acme.sh/account.conf`.

## Outputs

The deployer always writes:

- Clash YAML: path from `--local-output`
- Deployment info JSON: same path with `.info.json` suffix unless `--local-info-output` is passed

The info JSON contains panel URL, panel username/password, node server, port, UUID, protocol, transport, TLS mode, certificate paths, and validation status.

Do not commit generated YAML or `.info.json` files unless the user explicitly asks; they contain live credentials.

## Defaults

- Panel port: `2026`
- Inbound port: `443`
- Domain profiles: `VLESS + WS + TLS`, WebSocket path `/ray`
- IP-only profile: `VLESS + TCP`, no TLS
- Remote YAML path: `/root/<remark>-vless.yaml`

## Cloudflare Proxy Relay (orange cloud)

When the client's direct route to the VPS is congested or lossy (symptoms: single-digit Mbps or worse through the node while the VPS itself has healthy bandwidth server-to-server; high RTT and packet loss on ping), enable the Cloudflare proxy so traffic relays through Cloudflare's edge instead of the bad direct route:

- At deploy time: add `--cf-proxied` (cloudflare-domain profile only).
- After deploy: flip the record to Proxied (orange cloud) in the Cloudflare dashboard. No client YAML change is needed either way — the domain simply starts resolving to Cloudflare edge IPs.

Requirements: `VLESS + WS + TLS` on port `443` (the cloudflare-domain profile default) and zone SSL mode Full. Do not use with `ip-only` (no domain) or non-WebSocket transports.

Verify the relayed path from any machine:

```bash
curl -sk -o /dev/null -D - https://<domain>/ray | grep -iE "HTTP/|server:|sec-websocket|cf-ray"
# expect: HTTP 400, server: cloudflare, sec-websocket-version: 13

curl -sk --http1.1 -o /dev/null -w "%{http_code}\n" --max-time 10 \
  -H "Upgrade: websocket" -H "Connection: Upgrade" \
  -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" -H "Sec-WebSocket-Version: 13" \
  https://<domain>/ray
# expect: 101 (curl then times out holding the socket open - that is success)
```

Real case: Alibaba Cloud Indonesia -> China direct route gave 150 KB/s at peak hours; the same node through the Cloudflare relay measured 190 Mbps on fast.com. Keep direct (DNS-only) when the direct route is already good - the relay adds a hop and caps throughput at Cloudflare-edge quality.

## Cloudflare Best-IP Optimization (latency)

The Cloudflare relay fixes throughput but not latency: free-tier anycast often routes mainland-China users to a distant colo (e.g. LAX), so TLS handshakes can hit 2.5s at peak — the panel feels frozen even though bandwidth is fine. Different CF edge IPs from the *same* colo can have very different path quality; `scripts/cf_best_ip.py` scans hundreds of them and picks the fastest.

```bash
# Add CF ranges as DIRECT rules in the client proxy first (see below), then:
python3 scripts/cf_best_ip.py --yaml config/<node>-vless.yaml
# writes config/<node>-vless-cfip.yaml with `server:` swapped to the best IP
# servername/Host stay the domain, so the TLS cert still validates
```

Two mandatory gotchas learned in the field:

1. **Add CF ranges as DIRECT rules in the client's proxy config before scanning**, or the scan rides through the currently-selected proxy node and measures the wrong path. The 15 v4 ranges plus the node IP go at the very top of `rules:` as `IP-CIDR,<range>,DIRECT,no-resolve`.
2. **Never rank by raw TCP-connect time when the client runs TUN mode** — TUN forges the local TCP handshake to ~1ms, so every IP looks identical. Measure the TLS handshake instead (end-to-end, TUN can't fake it). The script already does this.

Real result: default IP TLS handshake 2.47s vs optimized IP 0.43s (5.7x faster), same node, same LAX colo. Re-run every few weeks — CF routing drifts.

## Unattended Best-IP Maintenance

`scripts/cf_auto_optimize.py` keeps the chosen IP good over time; `assets/com.example.cf-optimize.plist` runs it via launchd. Schedule it during local peak hours — an IP that benchmarks well at 3am tells you nothing about 10pm, which is when the route actually degrades.

Each run health-checks the configured IP (about 3 seconds) and exits unless it has degraded past a threshold or the last full scan is older than `RESCAN_DAYS`. On a real trigger it scans, applies the winner to both the local YAML and the Clash Verge profile, validates with the bundled mihomo binary, hot-reloads through the core's unix socket when that profile is active, and posts a desktop notification.

```bash
python3 scripts/cf_auto_optimize.py             # health check, scan only if needed
python3 scripts/cf_auto_optimize.py --force     # force a full scan
python3 scripts/cf_auto_optimize.py --dry-run   # measure and decide, touch nothing

cp assets/com.example.cf-optimize.plist ~/Library/LaunchAgents/    # edit paths first
launchctl load ~/Library/LaunchAgents/com.example.cf-optimize.plist
```

Safeguards worth keeping if you rewrite this:

- **Bind every measurement socket to the physical interface** (macOS `IP_BOUND_IF`). Without it the result depends on which proxy node happens to be selected. Measured on one machine: 225 of 660 CF IPs were reachable when bound versus "all 198 reachable at 2ms" when not — the latter was the TUN stack answering its own SYNs.
- **Resolve domains with a direct UDP DNS query**, not the system resolver. Under fake-ip TUN the system returns 198.18.x.x, so a health check would probe a placeholder address.
- **Require a meaningful margin before switching** (15% here). Peak-hour latency on a healthy IP swung 420-660ms across consecutive runs; a smaller margin just makes the config flap.
- **Filter candidates by throughput before ranking by latency.** The lowest-latency edges are often the most throttled: HKG IPs measured 384ms but only 0.6-1.2 Mbps, unusable for video, while LAX at 570ms delivered 85 Mbps.
- **Validate before applying and roll back on failure**, so a bad write can never take the proxy down unattended.

## Validation

After deployment, verify:

```bash
ssh <host> 'systemctl is-active x-ui; ss -ltnp | grep -E ":(443|2026)" || true'
```

For domain profiles, verify TLS/WebSocket externally:

```bash
curl -vkI --resolve <domain>:443:<ip> https://<domain>/ray
```

Expected result for `/ray` without a WebSocket upgrade is HTTP `400` with a `sec-websocket-version` header.

## Notes

Read `references/ops.md` when debugging or modifying the workflow.
