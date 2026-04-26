# Operational Reference

## Workflow By Profile

`cloudflare-domain`:

1. Read Cloudflare credentials from `CF_Key`/`CF_Email` or `--cf-source-host`.
2. Create or update a DNS-only A record.
3. Install 3X-UI.
4. Issue a Let's Encrypt certificate with `acme.sh --dns dns_cf`.
5. Create a `VLESS + WS + TLS` inbound.
6. Generate Clash YAML and `.info.json`.

`manual-domain`:

1. Require the user to create DNS manually before running.
2. Check that the domain resolves to the VPS IP unless `--skip-dns-check` is passed.
3. Install 3X-UI.
4. Issue a Let's Encrypt certificate with HTTP-01 standalone mode on port `80`.
5. Create a `VLESS + WS + TLS` inbound.
6. Generate Clash YAML and `.info.json`.

`ip-only`:

1. Install 3X-UI.
2. Create a `VLESS + TCP` inbound without TLS.
3. Generate Clash YAML and `.info.json`.

## Security Rules

- Do not print Cloudflare credentials.
- Do not save Cloudflare credentials in the skill or GitHub repository.
- Do not commit generated YAML files or `.info.json` files; they contain client UUIDs and panel credentials.
- Treat panel credentials and generated UUIDs as sensitive.

## 3X-UI Database Shape

The required table is usually:

```sql
inbounds(id, user_id, up, down, total, all_time, remark, enable, expiry_time,
traffic_reset, last_traffic_reset_time, listen, port, protocol, settings,
stream_settings, tag, sniffing)
```

Domain profiles use:

```json
{
  "network": "ws",
  "security": "tls",
  "tlsSettings": {
    "serverName": "<domain>",
    "certificates": [
      {
        "certificateFile": "/root/cert/<domain>/fullchain.pem",
        "keyFile": "/root/cert/<domain>/privkey.pem"
      }
    ]
  },
  "wsSettings": {
    "path": "/ray",
    "host": "<domain>"
  }
}
```

IP-only profile uses:

```json
{
  "network": "tcp",
  "security": "none",
  "tcpSettings": {
    "header": {"type": "none"}
  }
}
```

## Common Issues

- If SSH works only as `ubuntu`, add the local public key to `/root/.ssh/authorized_keys` through sudo before using the deployer.
- If `443` is listening on the server but times out externally, fix the cloud provider security group.
- If `manual-domain` certificate issuing fails, confirm DNS A record, TCP `80`, and that no other process is binding port `80`.
- If local DNS is affected by a proxy, verify with Cloudflare DNS-over-HTTPS or from another VPS.
- If `sqlite3` CLI is missing, use Python's `sqlite3` module; the deployer already does this.
