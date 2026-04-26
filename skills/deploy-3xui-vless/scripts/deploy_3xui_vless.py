#!/usr/bin/env python3
import argparse
import json
import os
import pathlib
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
import uuid


def run(cmd, *, input_text=None, capture=True, check=True):
    print("+ " + " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd, input=input_text, text=True, capture_output=capture, check=check)


def ssh(host, script, *, check=True):
    return run(["ssh", host, script], check=check)


def scp(src, dst):
    return run(["scp", "-q", src, dst])


def sh(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def get_cf_credentials(source_host):
    key = os.environ.get("CF_Key") or os.environ.get("SAVED_CF_Key")
    email = os.environ.get("CF_Email") or os.environ.get("SAVED_CF_Email")
    if key and email:
        return key.strip(), email.strip()
    if not source_host:
        raise SystemExit("Cloudflare mode requires --cf-source-host or CF_Key and CF_Email env vars.")
    result = ssh(source_host, "grep -E '^SAVED_CF_(Key|Email)=' /root/.acme.sh/account.conf")
    values = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip("'\"")
    key = values.get("SAVED_CF_Key")
    email = values.get("SAVED_CF_Email")
    if not key or not email:
        raise SystemExit(f"Cloudflare credentials not found on {source_host}.")
    return key, email


def cf_request(method, path, email, key, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4" + path,
        data=data,
        method=method,
        headers={"X-Auth-Email": email, "X-Auth-Key": key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        body = json.loads(response.read().decode())
    if not body.get("success"):
        raise SystemExit(f"Cloudflare API failed: {body}")
    return body


def upsert_cloudflare_dns(domain, zone, ip, email, key):
    zone_body = cf_request("GET", f"/zones?name={urllib.parse.quote(zone)}", email, key)
    zones = zone_body.get("result") or []
    if not zones:
        raise SystemExit(f"Cloudflare zone not found: {zone}")
    zone_id = zones[0]["id"]
    rec_body = cf_request(
        "GET",
        f"/zones/{zone_id}/dns_records?type=A&name={urllib.parse.quote(domain)}",
        email,
        key,
    )
    payload = {"type": "A", "name": domain, "content": ip, "ttl": 120, "proxied": False}
    records = rec_body.get("result") or []
    if records:
        result = cf_request("PUT", f"/zones/{zone_id}/dns_records/{records[0]['id']}", email, key, payload)
    else:
        result = cf_request("POST", f"/zones/{zone_id}/dns_records", email, key, payload)
    record = result["result"]
    print(f"DNS: {record['name']} -> {record['content']} proxied={record['proxied']}")


def resolve_ssh_hostname(host):
    result = run(["ssh", "-G", host], check=False)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "hostname":
            return parts[1]
    return None


def remote_public_ip(host):
    result = ssh(host, "curl -fsS https://api4.ipify.org || curl -fsS https://ipv4.icanhazip.com", check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def ensure_domain_points_to_ip(domain, ip, skip_dns_check):
    if skip_dns_check:
        return
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(domain, None, socket.AF_INET)}
    except socket.gaierror as exc:
        raise SystemExit(f"{domain} does not resolve yet. Create an A record pointing to {ip}. ({exc})")
    if ip not in addresses:
        raise SystemExit(f"{domain} resolves to {sorted(addresses)}, not {ip}. Fix DNS or pass --skip-dns-check.")


def install_3xui(host, panel_port):
    script = f"""
set -e
curl -fsSL https://raw.githubusercontent.com/mhsanaei/3x-ui/master/install.sh -o /tmp/3x-ui-install.sh
sed -i 's/ol)/ol | opencloudos)/' /tmp/3x-ui-install.sh
if command -v x-ui >/dev/null 2>&1 && systemctl list-unit-files | grep -q '^x-ui.service'; then
  echo '3X-UI already installed'
else
  printf 'y\\n{panel_port}\\n2\\n\\n' | bash /tmp/3x-ui-install.sh
fi
if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update && apt-get install -y python3; fi
  if command -v dnf >/dev/null 2>&1; then dnf install -y python3; fi
  if command -v yum >/dev/null 2>&1; then yum install -y python3; fi
fi
"""
    ssh(host, script)


def configure_panel(host, panel_port):
    panel = {
        "username": "xui-" + secrets.token_hex(4),
        "password": secrets.token_urlsafe(12),
        "web_base_path": secrets.token_urlsafe(14).replace("-", "").replace("_", "")[:18],
    }
    ssh(
        host,
        f"""
set -e
/usr/local/x-ui/x-ui setting -username {sh(panel['username'])} -password {sh(panel['password'])} -port {panel_port} -webBasePath {sh(panel['web_base_path'])}
systemctl restart x-ui
""",
    )
    return panel


def upload_cf_env(host, email, key):
    run(["ssh", host, "umask 077; cat > /root/.cf_env"], input_text=f"SAVED_CF_Key={key}\nSAVED_CF_Email={email}\n")


def ensure_acme(host):
    ssh(host, "test -x /root/.acme.sh/acme.sh || curl -s https://get.acme.sh | sh")


def issue_cert_cloudflare(host, domain):
    script = f"""
set -e
. /root/.cf_env
export CF_Key="$SAVED_CF_Key" CF_Email="$SAVED_CF_Email"
DOMAIN={sh(domain)}
mkdir -p "/root/cert/${{DOMAIN}}"
/root/.acme.sh/acme.sh --set-default-ca --server letsencrypt >/dev/null
/root/.acme.sh/acme.sh --issue --dns dns_cf -d "$DOMAIN" --keylength ec-256 --force
/root/.acme.sh/acme.sh --installcert -d "$DOMAIN" --ecc \
  --key-file "/root/cert/${{DOMAIN}}/privkey.pem" \
  --fullchain-file "/root/cert/${{DOMAIN}}/fullchain.pem" \
  --reloadcmd "systemctl restart x-ui"
chmod 600 "/root/cert/${{DOMAIN}}/privkey.pem"
chmod 644 "/root/cert/${{DOMAIN}}/fullchain.pem"
/usr/local/x-ui/x-ui cert -webCert "/root/cert/${{DOMAIN}}/fullchain.pem" -webCertKey "/root/cert/${{DOMAIN}}/privkey.pem"
systemctl restart x-ui
"""
    ensure_acme(host)
    ssh(host, script)


def issue_cert_http(host, domain):
    script = f"""
set -e
DOMAIN={sh(domain)}
mkdir -p "/root/cert/${{DOMAIN}}"
/root/.acme.sh/acme.sh --set-default-ca --server letsencrypt >/dev/null
systemctl stop x-ui || true
/root/.acme.sh/acme.sh --issue -d "$DOMAIN" --standalone --httpport 80 --keylength ec-256 --force
/root/.acme.sh/acme.sh --installcert -d "$DOMAIN" --ecc \
  --key-file "/root/cert/${{DOMAIN}}/privkey.pem" \
  --fullchain-file "/root/cert/${{DOMAIN}}/fullchain.pem" \
  --reloadcmd "systemctl restart x-ui"
chmod 600 "/root/cert/${{DOMAIN}}/privkey.pem"
chmod 644 "/root/cert/${{DOMAIN}}/fullchain.pem"
/usr/local/x-ui/x-ui cert -webCert "/root/cert/${{DOMAIN}}/fullchain.pem" -webCertKey "/root/cert/${{DOMAIN}}/privkey.pem"
systemctl restart x-ui
"""
    ensure_acme(host)
    ssh(host, script)


def open_firewall(host, ports):
    port_args = " ".join(str(p) for p in sorted(set(ports)))
    ssh(
        host,
        f"""
set +e
if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
  for p in {port_args}; do firewall-cmd --permanent --add-port=${{p}}/tcp; done
  firewall-cmd --reload
fi
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q '^Status: active'; then
  for p in {port_args}; do ufw allow ${{p}}/tcp; done
fi
""",
        check=False,
    )


def create_inbound(host, *, server, domain, inbound_port, ws_path, remark, proxy_name, tls_enabled):
    client_id = str(uuid.uuid4())
    email = f"{remark}-{secrets.token_hex(4)}"
    sub_id = secrets.token_urlsafe(8)
    remote_yaml = f"/root/{remark}-vless.yaml"
    py = r'''
import json, pathlib, sqlite3, sys
server, domain, port_s, ws_path, remark, proxy_name, client_id, email, sub_id, remote_yaml, tls_s = sys.argv[1:]
port = int(port_s)
tls_enabled = tls_s == "1"
settings = {
    "clients": [{
        "id": client_id, "flow": "", "email": email, "limitIp": 0,
        "totalGB": 0, "expiryTime": 0, "enable": True, "tgId": "",
        "subId": sub_id, "reset": 0,
    }],
    "decryption": "none",
    "fallbacks": []
}
if tls_enabled:
    stream_settings = {
        "network": "ws",
        "security": "tls",
        "externalProxy": [],
        "tlsSettings": {
            "serverName": domain,
            "minVersion": "1.2",
            "maxVersion": "1.3",
            "cipherSuites": "",
            "rejectUnknownSni": False,
            "disableSystemRoot": False,
            "enableSessionResumption": False,
            "certificates": [{
                "certificateFile": f"/root/cert/{domain}/fullchain.pem",
                "keyFile": f"/root/cert/{domain}/privkey.pem",
                "oneTimeLoading": False,
                "usage": "encipherment",
                "buildChain": False,
            }],
            "alpn": ["h2", "http/1.1"],
            "settings": {"fingerprint": "chrome"},
        },
        "wsSettings": {
            "acceptProxyProtocol": False,
            "path": ws_path,
            "host": domain,
            "headers": {},
            "heartbeatPeriod": 0,
        },
    }
else:
    stream_settings = {
        "network": "tcp",
        "security": "none",
        "externalProxy": [],
        "tcpSettings": {
            "acceptProxyProtocol": False,
            "header": {"type": "none"}
        },
    }
sniffing = {"enabled": False, "destOverride": ["http", "tls", "quic", "fakedns"], "metadataOnly": False, "routeOnly": False}
con = sqlite3.connect("/etc/x-ui/x-ui.db")
cur = con.cursor()
cur.execute("delete from client_traffics where inbound_id in (select id from inbounds where tag=? or port=?)", (f"inbound-{port}", port))
cur.execute("delete from inbounds where tag=? or port=?", (f"inbound-{port}", port))
cur.execute("""
insert into inbounds (user_id, up, down, total, all_time, remark, enable, expiry_time, traffic_reset, last_traffic_reset_time, listen, port, protocol, settings, stream_settings, tag, sniffing)
values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
""", (1, 0, 0, 0, 0, remark, 1, 0, "never", 0, "", port, "vless", json.dumps(settings, separators=(",", ":")), json.dumps(stream_settings, separators=(",", ":")), f"inbound-{port}", json.dumps(sniffing, separators=(",", ":"))))
inbound_id = cur.lastrowid
cur.execute("insert into client_traffics (inbound_id, enable, email, up, down, all_time, expiry_time, total, reset, last_online) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (inbound_id, 1, email, 0, 0, 0, 0, 0, 0, 0))
con.commit()
con.close()
if tls_enabled:
    yaml = f"""mixed-port: 7890
allow-lan: false
mode: rule
log-level: info
ipv6: false

proxies:
  - name: {proxy_name}
    type: vless
    server: {server}
    port: {port}
    uuid: {client_id}
    network: ws
    tls: true
    udp: true
    servername: {domain}
    client-fingerprint: chrome
    ws-opts:
      path: {ws_path}
      headers:
        Host: {domain}

proxy-groups:
  - name: PROXY
    type: select
    proxies:
      - {proxy_name}
      - DIRECT

rules:
  - GEOIP,LAN,DIRECT
  - GEOIP,CN,DIRECT
  - MATCH,PROXY
"""
else:
    yaml = f"""mixed-port: 7890
allow-lan: false
mode: rule
log-level: info
ipv6: false

proxies:
  - name: {proxy_name}
    type: vless
    server: {server}
    port: {port}
    uuid: {client_id}
    network: tcp
    tls: false
    udp: true

proxy-groups:
  - name: PROXY
    type: select
    proxies:
      - {proxy_name}
      - DIRECT

rules:
  - GEOIP,LAN,DIRECT
  - GEOIP,CN,DIRECT
  - MATCH,PROXY
"""
pathlib.Path(remote_yaml).write_text(yaml)
print(json.dumps({"inbound_id": inbound_id, "uuid": client_id, "email": email, "remote_yaml": remote_yaml}))
'''
    values = [server, domain or "", str(inbound_port), ws_path, remark, proxy_name, client_id, email, sub_id, remote_yaml, "1" if tls_enabled else "0"]
    script = "python3 - " + " ".join(map(sh, values)) + " <<'PY'\n" + py + "\nPY\nsystemctl restart x-ui\n"
    result = ssh(host, script)
    return json.loads(result.stdout.splitlines()[-1])


def validate(host, *, server, domain, ip, panel_port, inbound_port, tls_enabled):
    remote = ssh(
        host,
        f"""systemctl is-active x-ui
ss -ltnp | grep -E ':({inbound_port}|{panel_port})' || true
python3 - <<'PY'
import sqlite3
con = sqlite3.connect('/etc/x-ui/x-ui.db')
for row in con.execute('select id,port,protocol,remark,enable from inbounds'):
    print(row)
PY
""",
    )
    print(remote.stdout)
    with socket.create_connection((ip, inbound_port), timeout=10) as sock:
        if tls_enabled:
            context = ssl.create_default_context()
            with context.wrap_socket(sock, server_hostname=domain) as tls:
                cert = tls.getpeercert()
            names = [item[1] for item in cert.get("subjectAltName", []) if item[0] == "DNS"]
            if domain not in names:
                raise SystemExit(f"TLS certificate does not include {domain}: {names}")
            print(f"TLS OK: {domain}")
        else:
            print(f"TCP OK: {server}:{inbound_port}")


def main():
    parser = argparse.ArgumentParser(description="Deploy 3X-UI VLESS and Clash YAML.")
    parser.add_argument("--profile", choices=["cloudflare-domain", "manual-domain", "ip-only"], default="cloudflare-domain")
    parser.add_argument("--host", required=True, help="SSH host alias for the target VPS. Root SSH is expected.")
    parser.add_argument("--domain", help="DNS name for domain profiles, e.g. node.example.com.")
    parser.add_argument("--zone", help="Cloudflare zone for cloudflare-domain, e.g. example.com.")
    parser.add_argument("--cf-source-host", help="SSH host with /root/.acme.sh/account.conf containing SAVED_CF_Key and SAVED_CF_Email.")
    parser.add_argument("--ip", help="Target IPv4. Defaults to HostName from ssh config or remote public IP.")
    parser.add_argument("--panel-port", type=int, default=2026)
    parser.add_argument("--inbound-port", type=int, default=443)
    parser.add_argument("--ws-path", default="/ray")
    parser.add_argument("--remark", help="Inbound remark and filename prefix. Defaults to SSH host alias.")
    parser.add_argument("--proxy-name", help="Clash proxy name.")
    parser.add_argument("--local-output", help="Local Clash YAML output path.")
    parser.add_argument("--local-info-output", help="Local JSON output path. Defaults to <local-output>.info.json.")
    parser.add_argument("--skip-dns-check", action="store_true", help="Skip manual-domain DNS A-record preflight check.")
    args = parser.parse_args()

    ip = args.ip or resolve_ssh_hostname(args.host) or remote_public_ip(args.host)
    if not ip:
        raise SystemExit("Could not determine target IP. Pass --ip.")

    tls_enabled = args.profile in {"cloudflare-domain", "manual-domain"}
    if tls_enabled and not args.domain:
        raise SystemExit(f"{args.profile} requires --domain.")
    if args.profile == "cloudflare-domain" and not args.zone:
        raise SystemExit("cloudflare-domain requires --zone.")

    server = args.domain if tls_enabled else ip
    remark = args.remark or args.host.replace("vps", "").strip("-") or args.host
    proxy_name = args.proxy_name or f"{remark.upper()}-VLESS"
    if tls_enabled:
        proxy_name += "-WS-TLS" if not proxy_name.endswith("-WS-TLS") else ""
    else:
        proxy_name += "-TCP" if not proxy_name.endswith("-TCP") else ""

    local_output = pathlib.Path(args.local_output or f"./config/{remark}-vless.yaml").expanduser().resolve()
    local_info_output = pathlib.Path(args.local_info_output).expanduser().resolve() if args.local_info_output else local_output.with_suffix(".info.json")

    if args.profile == "cloudflare-domain":
        cf_key, cf_email = get_cf_credentials(args.cf_source_host)
        upsert_cloudflare_dns(args.domain, args.zone, ip, cf_email, cf_key)
    elif args.profile == "manual-domain":
        ensure_domain_points_to_ip(args.domain, ip, args.skip_dns_check)

    install_3xui(args.host, args.panel_port)
    panel = configure_panel(args.host, args.panel_port)

    if args.profile == "cloudflare-domain":
        upload_cf_env(args.host, cf_email, cf_key)
        issue_cert_cloudflare(args.host, args.domain)
    elif args.profile == "manual-domain":
        issue_cert_http(args.host, args.domain)

    open_firewall(args.host, [args.panel_port, args.inbound_port, 80 if args.profile == "manual-domain" else args.inbound_port])
    metadata = create_inbound(
        args.host,
        server=server,
        domain=args.domain,
        inbound_port=args.inbound_port,
        ws_path=args.ws_path,
        remark=remark,
        proxy_name=proxy_name,
        tls_enabled=tls_enabled,
    )
    local_output.parent.mkdir(parents=True, exist_ok=True)
    scp(f"{args.host}:{metadata['remote_yaml']}", str(local_output))

    validation = {"status": "not_run"}
    try:
        validate(
            args.host,
            server=server,
            domain=args.domain,
            ip=ip,
            panel_port=args.panel_port,
            inbound_port=args.inbound_port,
            tls_enabled=tls_enabled,
        )
        validation = {"status": "verified", "checked_from": "local", "inbound_port": args.inbound_port}
    except Exception as exc:
        validation = {
            "status": "needs_cloud_firewall_check",
            "error": str(exc),
            "required_ports": [args.inbound_port, args.panel_port],
        }
        print(f"Validation warning: {exc}", file=sys.stderr)

    deployment_info = {
        "profile": args.profile,
        "ssh_host": args.host,
        "server_ip": ip,
        "panel_url": f"https://{args.domain or ip}:{args.panel_port}/{panel['web_base_path']}",
        "panel_username": panel["username"],
        "panel_password": panel["password"],
        "panel_port": args.panel_port,
        "panel_web_base_path": panel["web_base_path"],
        "proxy_name": proxy_name,
        "server": server,
        "domain": args.domain,
        "inbound_port": args.inbound_port,
        "ws_path": args.ws_path if tls_enabled else None,
        "protocol": "vless",
        "transport": "ws" if tls_enabled else "tcp",
        "tls": tls_enabled,
        "client_email": metadata["email"],
        "client_uuid": metadata["uuid"],
        "local_yaml": str(local_output),
        "local_info": str(local_info_output),
        "remote_yaml": metadata["remote_yaml"],
        "certificate_fullchain": f"/root/cert/{args.domain}/fullchain.pem" if tls_enabled else None,
        "certificate_key": f"/root/cert/{args.domain}/privkey.pem" if tls_enabled else None,
        "external_validation": validation,
    }
    local_info_output.parent.mkdir(parents=True, exist_ok=True)
    local_info_output.write_text(json.dumps(deployment_info, indent=2) + "\n")
    print(json.dumps(deployment_info, indent=2))


if __name__ == "__main__":
    if not shutil.which("ssh") or not shutil.which("scp"):
        raise SystemExit("ssh and scp are required.")
    main()
