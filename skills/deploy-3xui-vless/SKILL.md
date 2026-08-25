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
