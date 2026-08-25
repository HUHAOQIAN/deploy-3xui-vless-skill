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

## Slow Node Diagnosis

Work through these layers before blaming the VPS:

1. Server ingress: `curl -o /dev/null -sw "%{speed_download}\n" http://cachefly.cachefly.net/50mb.test` on the VPS.
2. Server egress, no client leg: scp a test file server-to-server between two VPSes (single stream, then 4 parallel). Healthy numbers here mean the VPS and its bandwidth plan are fine.
3. Client leg: ping/traceroute the node IP from the client. High RTT for the geography (e.g. 400+ ms to a neighboring country) plus packet loss means a bad or detoured route.
4. Beware nested measurements: if the client machine runs a TUN/system proxy, tests toward the new node (ssh, ping, speed tests) may silently ride through the currently selected proxy node. Verify with `echo $SSH_CLIENT` on the target - if it shows another proxy's IP, add a DIRECT rule for the node IP (`IP-CIDR,<ip>/32,DIRECT,no-resolve`) before trusting any measurement.

If layers 1-2 are healthy and layer 3 is bad, the fix is routing, not the server: enable the Cloudflare proxy relay (see SKILL.md), or change entry point.

3x-ui v3.7+ notes: inbounds must be created through `/panel/api` with an `Authorization: Bearer` token (`x-ui setting -getApiToken`); raw sqlite writes break against the restructured schema, and `/login` sits behind CSRF protection. The panel serves HTTPS once a web certificate is installed. Repeated `acme.sh --force` issuance hits Let's Encrypt rate limits (HTTP 429) - the deployer skips issuance while the existing certificate is valid for 30+ days.
