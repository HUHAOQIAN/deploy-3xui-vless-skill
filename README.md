# Deploy 3X-UI VLESS Skill

This repository contains an agent skill that deploys 3X-UI on a VPS and generates a Clash Verge YAML. It works with both Claude Code and Codex.

It supports three beginner-friendly modes:

- Cloudflare domain: best and most automated.
- Manual domain: use any DNS provider, but create the DNS record yourself.
- IP only: no domain required, simplest fallback, no TLS.

## Install

### Claude Code

```bash
mkdir -p ~/.claude/skills
cp -R skills/deploy-3xui-vless ~/.claude/skills/
```

Then start a new Claude Code session and ask:

```text
Use the deploy-3xui-vless skill to deploy my VPS.
```

### Codex

```bash
mkdir -p ~/.codex/skills
cp -R skills/deploy-3xui-vless ~/.codex/skills/
```

Then start a new Codex session and ask:

```text
Use deploy-3xui-vless to deploy my VPS.
```

## Before You Start

You need SSH access to the VPS. Root SSH is easiest.

If your provider gives you `ubuntu` plus a password, ask your agent (Claude Code or Codex) to:

```text
Add my local SSH public key to ubuntu, then use sudo to add it to root, then create an SSH config alias.
```

Open these ports in your cloud provider security group:

- TCP 443: required for the node by default.
- TCP 2026: optional, for public 3X-UI panel access.
- TCP 80: required only for manual-domain certificate issuing and renewal.

## Option 1: Cloudflare Domain

Use this if your domain is managed by Cloudflare.

Set Cloudflare credentials locally:

```bash
export CF_Key='your-cloudflare-global-api-key'
export CF_Email='you@example.com'
```

Run:

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile cloudflare-domain \
  --host myvps \
  --domain node.example.com \
  --zone example.com \
  --local-output ./config/node-vless.yaml
```

Add `--cf-proxied` to relay traffic through Cloudflare's edge (orange cloud) — use this when the direct route between you and the VPS is congested; the client YAML stays the same. You can also flip the orange cloud on later in the Cloudflare dashboard.

The script creates DNS, issues a certificate, configures 3X-UI, and writes:

```text
./config/node-vless.yaml
./config/node-vless.info.json
```

## Option 2: Manual Domain

Use this if your domain is not on Cloudflare.

First create an A record at your DNS provider:

```text
node.example.com -> your VPS public IP
```

Make sure TCP 80 is open, then run:

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile manual-domain \
  --host myvps \
  --domain node.example.com \
  --local-output ./config/node-vless.yaml
```

## Option 3: IP Only

Use this if you only have a VPS IP and no domain.

```bash
python3 "${SKILL_DIR:-$HOME/.claude/skills/deploy-3xui-vless}"/scripts/deploy_3xui_vless.py \
  --profile ip-only \
  --host myvps \
  --local-output ./config/node-vless.yaml
```

This creates VLESS over TCP without TLS. It is easy to use, but the domain-based TLS modes are better for long-term use.

## Output Files

The YAML file is for Clash Verge.

The `.info.json` file stores the deployment result:

- panel URL
- panel username and password
- server/domain
- node port
- UUID
- protocol and transport
- certificate paths
- validation status

Do not commit generated YAML or `.info.json` files. They contain live credentials.

## Troubleshooting

If SSH works but the node does not connect, check the cloud security group first.

From another machine:

```bash
nc -vz your.server.ip 443
```

For domain modes:

```bash
curl -vkI --resolve node.example.com:443:your.server.ip https://node.example.com/ray
```

Expected result for `/ray` is HTTP `400` with a `sec-websocket-version` header. That means the TLS and WebSocket endpoint are alive.

