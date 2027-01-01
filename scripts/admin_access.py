"""Production browser origin and an optional, isolated systemd Caddy site."""

from http.client import HTTPConnection, HTTPSConnection, HTTPException
import errno
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

import admin_host as host
import admin_transaction as trx
from release_identity import require
from runtime_root import read_settings

UNIT = Path("/etc/systemd/system/fertile-https.service")
SITE = host.STATE / "Caddyfile"
BINARY = Path("/usr/bin/caddy")
SERVICE = f"""[Unit]
Description=Fertile HTTPS
After=network-online.target
Wants=network-online.target
ConditionPathExists={SITE}

[Service]
DynamicUser=yes
StateDirectory=fertile-https
Environment=HOME=/var/lib/fertile-https
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ExecStart=/usr/bin/caddy run --adapter caddyfile --config {SITE}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
""".encode()


def options(parser, required):
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("--local-only", action="store_true", help="仅本机，停用安装器管理的 HTTPS")
    group.add_argument("--domain", help="自动安装 Caddy，申请并续期域名证书")
    group.add_argument("--public-origin", help="复用已有 HTTPS 来源，含受信 IP 和可选端口")


def domain_name(name):
    require(name.isascii(), "请使用 ASCII 域名")
    name = name.lower()
    labels = name.split(".")
    require(
        1 < len(labels)
        and len(name) <= 253
        and re.fullmatch("[a-z][a-z0-9-]*", labels[-1])
        and all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels),
        "请填写完整域名（ASCII），不要包含协议、路径或端口",
    )
    return name


def origin(value):
    require(
        re.fullmatch(r"https://[a-zA-Z0-9.\-:\[\]]+/?", value),
        "只接受 HTTPS 来源，不含路径、凭据或查询",
    )
    url = urlsplit(value)
    name = url.hostname or ""
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        name = domain_name(name)
    else:
        name = f"[{ip}]" if ip.version == 6 else str(ip)
    require(
        url.port != 0
        and not url.netloc.endswith(":")
        and re.fullmatch(r"(?:\[[a-fA-F0-9:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", url.netloc),
        "HTTPS 地址或端口无效",
    )
    return "https://" + name + (f":{url.port}" if url.port and url.port != 443 else "")


def select(args, installed):
    explicit = args.local_only or args.domain is not None or args.public_origin is not None
    if args.action == "install" and args.role != "production":
        require(not explicit, "访问方式仅用于 install.sh production")
        return None
    if not explicit:
        if installed:
            return None
        if not args.dry_run and sys.stdin.isatty() and sys.stdout.isatty():
            answer = input(
                "如何访问管理页面？[1] 仅本机  2 自动配置 HTTPS  3 复用已有 HTTPS  "
            ).strip()
            require(answer in ("", "1", "2", "3"), "请选择 1、2 或 3")
            if answer == "2":
                args.domain = input("域名 ").strip()
            elif answer == "3":
                args.public_origin = input("已有 HTTPS 来源 ").strip()
    if args.domain is not None:
        return ("https://" + domain_name(args.domain), True)
    if args.public_origin is not None:
        return (origin(args.public_origin), False)
    return ("", False)


def site(name, port):
    return f"""{{
    admin off
    log {{
        output discard
    }}
}}
{name} {{
    reverse_proxy 127.0.0.1:{port}
}}
""".encode()


def owned():
    if os.path.lexists(UNIT):
        require(not SITE.is_symlink(), "请核查 Caddyfile")
        require(not UNIT.is_symlink() and UNIT.read_bytes() == SERVICE, f"拒绝覆盖已有 {UNIT}")
        return True
    require(not os.path.lexists(SITE), f"请先核查已有 {SITE}")
    return False


def precheck(name, active):
    addresses = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    require(
        addresses and all(ipaddress.ip_address(row[4][0]).is_global for row in addresses),
        "请检查域名的公网 A/AAAA 解析",
    )
    if active:
        return
    for family, address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
        for port in (80, 443):
            try:
                with socket.socket(family) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((address, port))
            except OSError as error:
                if family == socket.AF_INET6 and error.errno in (
                    errno.EAFNOSUPPORT,
                    errno.EADDRNOTAVAIL,
                ):
                    continue
                raise ValueError(
                    f"请核查 {address} 端口 {port}，已有网关请用 --public-origin"
                ) from error


def preview(entry):
    value, auto = entry
    port = host.ports(host.public_config())[0]
    print(f"Web 上游 http://127.0.0.1:{port}，访问方式 {value or '仅本机'}")
    managed = owned()
    if auto:
        print("将使用专用 Caddy 服务自动签发和续期，请确认 DNS 指向本机且公网可达 TCP 80/443")
        if not managed:
            require(
                not shutil.which("caddy", path=host.SHELL_PATH)
                and not any(
                    os.path.lexists(p)
                    for p in (
                        "/etc/caddy",
                        "/etc/systemd/system/caddy.service",
                        "/run/systemd/system/caddy.service",
                        "/lib/systemd/system/caddy.service",
                    )
                ),
                "检测到已有 Caddy，请手动接入并使用 --public-origin",
            )
        precheck(value[8:], managed and SITE.exists())
    elif managed and SITE.exists():
        print("将停用安装器管理的 HTTPS 服务")
    if not auto:
        print("外部网关由持有者维护，需要停止公网访问时请同时关闭外部转发")
    return port


def prepare():
    # Record ownership first: a retry after an interrupted package install must
    # not mistake this installer's own caddy.service mask for a foreign Caddy.
    fresh = not owned()
    if fresh:
        host.atomic(UNIT, SERVICE)
    if fresh or not BINARY.exists():
        # Prevent the Debian package from starting its example site on port 80.
        trx.systemctl("mask", "caddy.service")
    if not BINARY.exists():
        host.install_dependencies(["caddy"])
    trx.systemctl("daemon-reload")
    require(BINARY.is_file(), "请检查 caddy 软件包")


def publish(contents):
    if contents is None:
        trx.systemctl("disable", "--now", UNIT.name)
        SITE.unlink(missing_ok=True)
        return
    host.atomic(SITE, contents)
    subprocess.run(
        [str(BINARY), "validate", "--adapter", "caddyfile", "--config", str(SITE)],
        env=host.SAFE,
        check=True,
        timeout=20,
    )
    trx.systemctl("enable", UNIT.name)
    trx.systemctl("restart", UNIT.name)


def check_browser(value, port):
    checks = [("/", 200), ("/api/v1/me/capabilities", 200)]
    if value:
        checks.append(("/manage/production/", 401))
    for path, expected in checks:
        client = (
            HTTPSConnection(urlsplit(value).hostname or "", urlsplit(value).port, timeout=6)
            if value
            else HTTPConnection("127.0.0.1", port, timeout=6)
        )
        try:
            client.request("GET", path, headers={"Origin": value} if value else {})
            with client.getresponse() as response:
                require(
                    response.status == expected, f"{path} 返回 {response.status}，请检查同站转发"
                )
                if path == "/api/v1/me/capabilities":
                    data = json.loads(response.read(65536))
                    require(
                        isinstance(data, dict)
                        and data.get("subject") == "anonymous"
                        and data.get("products") == []
                        and "csrf_token" not in data,
                        "游客权限异常",
                    )
        finally:
            client.close()


def wait_browser(value, port, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            check_browser(value, port)
            return
        except ssl.SSLCertVerificationError:
            raise
        except (OSError, HTTPException, ValueError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"入口验证失败 {error}") from error
            time.sleep(2)


def configure(entry, port):
    value, auto = entry
    previous = read_settings(host.ROOT / "config/runtime.env").get("WEB_PUBLIC_ORIGIN", "")
    if previous:
        origin(previous)
    if auto:
        prepare()
    before = SITE.read_bytes() if SITE.exists() else None
    if before is not None:
        require(
            previous and before == site(urlsplit(previous).hostname, port),
            "受管站点与实例不一致，请先核查 Caddyfile、WEB_PORT 和 WEB_PUBLIC_ORIGIN",
        )
    after = site(value[8:], port) if auto else None
    changed = value != previous
    publishing = False
    try:
        if changed:
            print("将仅重启 Web，浏览器需重新登录", flush=True)
            host.helper("origin", value)
            trx.systemctl("restart", "fertile-web.service")
            wait_browser("", port, 45)
        if before != after:
            publishing = True
            publish(after)
        elif auto:
            trx.systemctl("enable", "--now", UNIT.name)
        if value:
            wait_browser(value, port, 180 if auto else 10)
    except Exception:
        try:
            if publishing:
                publish(before)
        finally:
            if changed:
                host.helper("origin", previous)
                trx.systemctl("restart", "fertile-web.service")
        raise
    print(f"访问入口已验证 {value or '仅本机'}")


class AccessPending(RuntimeError):
    """Local services passed their check; only the public entry needs a retry."""


def retry_command(entry):
    value, auto = entry
    if auto:
        return f"sudo fertile access --domain {value[8:]}"
    if value:
        return f"sudo fertile access --public-origin {value}"
    return "sudo fertile access --local-only"


def apply(entry):
    if entry is None:
        return
    require((host.ROOT / "secrets/production.enabled").is_file(), "请先初始化生产机")
    port = host.ports(host.public_config())[0]
    wait_browser("", port, 45)
    try:
        configure(entry, preview(entry))
    except Exception as error:
        wait_browser("", port, 45)
        command = retry_command(entry)
        raise AccessPending(
            host.say(
                f"本机服务：已就绪，http://127.0.0.1:{port} 通过检查，数据、配置和管理密钥保持不变。\n"
                f"公网入口：{entry[0] or '仅本机'} 未就绪，{error}。\n"
                f"恢复：核查 DNS、端口、网关和证书，或等待系统更新结束后原地执行 {command}，"
                "再运行 sudo fertile doctor。无需重装或重置管理密钥，也可改用 --local-only",
                f"Local services: ready, http://127.0.0.1:{port} passed; data, configuration "
                "and admin keys are unchanged.\n"
                f"Public entry: {entry[0] or 'local only'} is not ready: {error}.\n"
                f"Recovery: check DNS, ports, gateway and certificates, or wait for system "
                f"updates to finish, then run {command} in place and sudo fertile doctor. "
                "No reinstall or admin key reset is needed; --local-only is also available",
            )
        ) from error
