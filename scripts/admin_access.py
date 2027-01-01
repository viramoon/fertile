"""Production browser origin, read-only UFW preflight, and isolated systemd Caddy site."""

from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import errno
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import admin_host as host
import admin_transaction as trx
from release_identity import require
from runtime_root import read_settings

UNIT = Path("/etc/systemd/system/fertile-https.service")
SITE = host.STATE / "Caddyfile"
BINARY = Path("/usr/bin/caddy")
POLL_INTERVAL = 2
PROGRESS_INTERVAL = 15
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

UFW_PROFILE_PORTS = {
    "nginx full": frozenset({80, 443}),
    "www full": frozenset({80, 443}),
    "apache full": frozenset({80, 443}),
    "caddy": frozenset({80, 443}),
    "nginx http": frozenset({80}),
    "www": frozenset({80}),
    "apache": frozenset({80}),
    "http": frozenset({80}),
    "nginx https": frozenset({443}),
    "www secure": frozenset({443}),
    "apache secure": frozenset({443}),
    "https": frozenset({443}),
    "openssh": frozenset(),
    "ssh": frozenset(),
}
UFW_RULE_ROW = re.compile(
    r"^(.+?)\s+(ALLOW|DENY|REJECT|LIMIT)(?:\s+(IN|OUT|FWD))?\s+(.+)$",
    re.IGNORECASE,
)
CADDY_HINT_WORDS = (
    "error",
    "warn",
    "acme",
    "certificate",
    "challenge",
    "tls",
    "bind",
    "dial",
    "failed",
    "timeout",
    "refused",
    "denied",
)


def sanitize_text(value, *, limit=240, ascii_only=False):
    """Redact credentials, headers, query parameters and long tokens from diagnostics."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", " ", str(value or ""))
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = re.sub(
        r"(?i)\b(authorization|proxy-authorization|cookie|set-cookie|x-csrf-token)\s*[:=]\s*\S+",
        r"\1=[REDACTED]",
        text,
    )
    text = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text)
    text = re.sub(
        r"(?i)\b(web_admin_token|api[_-]?key|token|secret|password|passwd|credential)"
        r"\s*[:=]\s*['\"]?[^\s'\";,]+",
        r"\1=[REDACTED]",
        text,
    )
    text = re.sub(r"(https?://)[^\s/@:]+:[^\s/@]+@", r"\1[REDACTED]@", text)
    text = re.sub(r"(https?://[^\s?'\"#]+)\?[^\s'\"#]*", r"\1?[REDACTED]", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text)
    text = re.sub(
        r"(?<![A-Za-z0-9/_.:-])[A-Za-z0-9_~+/-]{36,}={0,2}(?![A-Za-z0-9/_.:-])",
        "[REDACTED]",
        text,
    )
    text = " ".join(text.split())
    if ascii_only:
        text = text.encode("ascii", "replace").decode("ascii")
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _mark_error(error, **attrs):
    for key, val in attrs.items():
        try:
            setattr(error, key, val)
        except AttributeError:
            pass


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
    # Emit runtime warnings/errors (such as ACME issuance or upstream failures)
    # to the service journal without enabling site-level HTTP access logs.
    return f"""{{
    admin off
    log {{
        output stderr
        level WARN
    }}
}}
{name} {{
    reverse_proxy 127.0.0.1:{port}
}}
""".encode()


def legacy_site(name, port):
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


class UfwBlockedError(ValueError):
    """UFW is active and definitively blocks public TCP 80 and/or 443."""

    def __init__(self, zh, en, *, blocked_ports=(), default_incoming="deny"):
        self.zh = zh
        self.en = en
        self.blocked_ports = tuple(blocked_ports)
        self.default_incoming = default_incoming
        super().__init__(host.say(zh, en))


@dataclass(frozen=True)
class UfwReport:
    state: str
    reason: str
    default_incoming: str | None
    blocked_ports: tuple[int, ...]
    zh: str
    en: str

    def message(self):
        return host.say(self.zh, self.en)


def _parse_port_spec(spec):
    """Return (matched_ports_among_80_443, unknown_format) for a TCP/any port token."""
    token = spec.strip().lower()
    if "/" in token:
        ports_part, proto = token.rsplit("/", 1)
        if proto != "tcp":
            return frozenset(), False
    else:
        ports_part = token
    if not re.fullmatch(r"[0-9,:]+", ports_part):
        return frozenset(), True
    matched: set[int] = set()
    for item in ports_part.split(","):
        if not item:
            return frozenset(), True
        if ":" in item:
            bounds = item.split(":")
            if len(bounds) != 2 or not all(b.isdigit() for b in bounds):
                return frozenset(), True
            low, high = int(bounds[0]), int(bounds[1])
            if low > high or high > 65535:
                return frozenset(), True
            for target in (80, 443):
                if low <= target <= high:
                    matched.add(target)
        else:
            val = int(item)
            if val > 65535:
                return frozenset(), True
            if val in (80, 443):
                matched.add(val)
    return frozenset(matched), False


def _is_v6_token(text):
    lowered = text.lower()
    if "(v6)" in lowered:
        return True
    # Port ranges like 80:443/tcp contain one colon; IPv6 addresses/CIDRs contain >= 2.
    return text.count(":") >= 2


def _parse_ufw_to(raw_to):
    """Return (ports, scoped_to, unknown_profile) for a UFW 'To' column."""
    cleaned = re.sub(r"\s*\(v6\)\s*", " ", raw_to, flags=re.IGNORECASE).strip()
    scoped = False
    if re.search(r"\bon\s+\S+", cleaned, flags=re.IGNORECASE):
        scoped = True
        cleaned = re.sub(r"\s*\bon\s+\S+", "", cleaned, flags=re.IGNORECASE).strip()
    lowered = cleaned.lower()
    if lowered in ("anywhere", "0.0.0.0/0", "::/0"):
        return frozenset({80, 443}), scoped, False
    if lowered in UFW_PROFILE_PORTS:
        return UFW_PROFILE_PORTS[lowered], scoped, False
    # Handle verbose expansion such as '80,443/tcp (Nginx Full)' or '22/tcp (OpenSSH)'.
    annotated = re.match(r"^([0-9,:]+(?:/[A-Za-z0-9]+)?)\s*\(.*\)\s*$", cleaned)
    if annotated:
        ports, unknown = _parse_port_spec(annotated.group(1))
        if not unknown:
            return ports, scoped, False
    parts = cleaned.split()
    if len(parts) == 2 and parts[0].lower() not in ("anywhere", "0.0.0.0/0", "::/0"):
        ports, unknown = _parse_port_spec(parts[1])
        if not unknown:
            return ports, True, False
    if len(parts) == 1:
        ports, unknown = _parse_port_spec(parts[0])
        if not unknown:
            return ports, scoped, False
    return frozenset(), scoped, True


def inspect_ufw(addresses=()):
    """Read-only inspection of UFW status, default incoming policy and 80/443 rules."""
    search_path = host.SAFE.get("PATH", host.SHELL_PATH)
    ufw_bin = shutil.which("ufw", path=search_path)
    if ufw_bin is None:
        return UfwReport(
            state="indeterminate",
            reason="missing_command",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                "UFW 预检限制：未检测到 ufw 命令，无法通过 UFW 判断本机防火墙策略；"
                "请自行核对 iptables/nftables、云厂商安全组及公网 DNS 已放行入站 TCP 80/443"
                "（安装器不会修改防火墙）。"
            ),
            en=(
                "UFW precheck limitation: ufw command not found, so host firewall policy cannot "
                "be verified via UFW; check iptables/nftables, cloud security groups and public "
                "DNS for inbound TCP 80/443 (installer never modifies firewall rules)."
            ),
        )
    try:
        result = subprocess.run(
            [ufw_bin, "status", "verbose"],
            env={**host.SAFE, "LC_ALL": "C.UTF-8", "LANGUAGE": ""},
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as error:
        note_zh = sanitize_text(error, limit=120)
        note_en = sanitize_text(error, limit=120, ascii_only=True)
        return UfwReport(
            state="indeterminate",
            reason="exec_error",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                f"UFW 预检限制：只读执行 ufw status verbose 失败（{note_zh}），无法判断防火墙是否阻断；"
                "请核对系统防火墙、云防火墙及公网 DNS（安装器不会修改防火墙）。"
            ),
            en=(
                f"UFW precheck limitation: read-only ufw status verbose failed ({note_en}); "
                "verify host firewall, cloud firewall and public DNS manually (installer never "
                "modifies firewall rules)."
            ),
        )
    combined = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        lowered = combined.lower()
        if any(
            phrase in lowered
            for phrase in ("need to be root", "permission denied", "operation not permitted")
        ):
            return UfwReport(
                state="indeterminate",
                reason="permission_denied",
                default_incoming=None,
                blocked_ports=(),
                zh=(
                    "UFW 预检限制：当前权限不足，无法只读查询 UFW 状态与规则；"
                    "请使用 sudo 执行或运行 sudo ufw status verbose 核对入站 TCP 80/443、"
                    "云防火墙与公网 DNS（安装器不会修改防火墙）。"
                ),
                en=(
                    "UFW precheck limitation: insufficient privileges to read UFW status and "
                    "rules; run with sudo or check sudo ufw status verbose, cloud firewall and "
                    "public DNS for inbound TCP 80/443 (installer never modifies firewall rules)."
                ),
            )
        return UfwReport(
            state="indeterminate",
            reason="command_failed",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                "UFW 预检限制：ufw status verbose 返回非零状态，无法静态确认本机防火墙规则；"
                "请核对系统防火墙、云防火墙及公网 DNS（安装器不会修改防火墙）。"
            ),
            en=(
                "UFW precheck limitation: ufw status verbose exited non-zero; verify host "
                "firewall, cloud firewall and public DNS manually (installer never modifies "
                "firewall rules)."
            ),
        )
    status_match = re.search(r"(?im)^Status:\s*(\S+)", result.stdout)
    if not status_match:
        return UfwReport(
            state="indeterminate",
            reason="unparsed_status",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                "UFW 预检限制：无法解析 UFW 状态输出，跳过阻断判定以避免误报；"
                "请手动核对 TCP 80/443 防火墙、云安全组与公网 DNS。"
            ),
            en=(
                "UFW precheck limitation: could not parse UFW status output; check TCP 80/443 "
                "host firewall, cloud security groups and public DNS manually."
            ),
        )
    ufw_state = status_match.group(1).lower()
    if ufw_state == "inactive":
        return UfwReport(
            state="inactive",
            reason="inactive",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                "UFW 预检：本机 UFW 未启用（inactive）；仍请确认其他本机防火墙、"
                "云厂商安全组和公网 DNS 已放行并指向入站 TCP 80/443。"
            ),
            en=(
                "UFW precheck: UFW is inactive; still confirm any other host firewall, cloud "
                "security groups and public DNS allow inbound TCP 80/443."
            ),
        )
    if ufw_state != "active":
        return UfwReport(
            state="indeterminate",
            reason="unknown_status",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                f"UFW 预检限制：未知 UFW 状态（{sanitize_text(ufw_state, limit=32)}），"
                "请手动核对 TCP 80/443 入站规则、云防火墙与公网 DNS。"
            ),
            en=(
                "UFW precheck limitation: unrecognized UFW status; verify inbound TCP 80/443, "
                "cloud firewall and public DNS manually."
            ),
        )
    default_match = re.search(
        r"(?im)^Default:.*?\b(allow|deny|reject)\s*\(incoming\)", result.stdout
    )
    if not default_match:
        return UfwReport(
            state="indeterminate",
            reason="unparsed_default",
            default_incoming=None,
            blocked_ports=(),
            zh=(
                "UFW 预检限制：UFW 已启用但无法解析默认入站策略，避免误报；"
                "请运行 sudo ufw status verbose 核对 TCP 80/443 入站放行、云防火墙与公网 DNS。"
            ),
            en=(
                "UFW precheck limitation: UFW is active but default incoming policy could not be "
                "parsed; run sudo ufw status verbose to verify TCP 80/443, cloud firewall and DNS."
            ),
        )
    default_incoming = default_match.group(1).lower()
    lines = result.stdout.splitlines()
    sep_index = next(
        (idx for idx, row in enumerate(lines) if re.match(r"^\s*-+\s+-+\s+-+\s*$", row)),
        None,
    )
    if sep_index is None:
        header_prefixes = ("status:", "logging:", "default:", "new profiles:", "to ")
        extra = [
            row.strip()
            for row in lines
            if row.strip() and not row.strip().lower().startswith(header_prefixes)
        ]
        if extra:
            return UfwReport(
                state="indeterminate",
                reason="unparsed_rules",
                default_incoming=default_incoming,
                blocked_ports=(),
                zh=(
                    "UFW 预检限制：UFW 规则表格式无法完整解析，避免误报；"
                    "请运行 sudo ufw status verbose 核对 TCP 80/443、云防火墙与公网 DNS。"
                ),
                en=(
                    "UFW precheck limitation: UFW rule table could not be parsed reliably; run "
                    "sudo ufw status verbose to verify TCP 80/443, cloud firewall and DNS."
                ),
            )
        rule_rows: list[str] = []
    else:
        rule_rows = [row.strip() for row in lines[sep_index + 1 :] if row.strip()]

    parsed_rules = []
    saw_v6 = False
    for row in rule_rows:
        stripped = re.split(r"\s+#", row, maxsplit=1)[0].rstrip()
        if not stripped:
            continue
        match = UFW_RULE_ROW.match(stripped)
        if not match:
            return UfwReport(
                state="indeterminate",
                reason="complex_rules",
                default_incoming=default_incoming,
                blocked_ports=(),
                zh=(
                    "UFW 预检限制：检测到无法静态归类的复杂 UFW 规则，避免误报；"
                    "请手动核对 TCP 80/443 入站放行、云防火墙与公网 DNS。"
                ),
                en=(
                    "UFW precheck limitation: complex UFW rules cannot be classified statically; "
                    "verify inbound TCP 80/443, cloud firewall and public DNS manually."
                ),
            )
        to_col, act_col, dir_col, from_col = match.groups()
        direction = (dir_col or "IN").upper()
        if direction in ("OUT", "FWD") or "(out)" in to_col.lower() or "(out)" in from_col.lower():
            continue
        is_v6 = _is_v6_token(to_col) or _is_v6_token(from_col)
        if is_v6:
            saw_v6 = True
        from_clean = re.sub(r"\s*\(v6\)\s*", "", from_col, flags=re.IGNORECASE).strip().lower()
        from_unrestricted = from_clean in ("anywhere", "0.0.0.0/0", "::/0")
        ports, scoped_to, unknown_profile = _parse_ufw_to(to_col)
        parsed_rules.append(
            {
                "family": 6 if is_v6 else 4,
                "action": act_col.upper(),
                "ports": ports,
                "unconditional": (not scoped_to) and from_unrestricted,
                "unknown_profile": unknown_profile,
            }
        )

    ips = []
    for item in addresses:
        try:
            ips.append(ipaddress.ip_address(item[4][0]))
        except (IndexError, TypeError, ValueError):
            continue
    families = sorted({ip.version for ip in ips}) or [4]

    outcomes: dict[tuple[int, int], str] = {}
    for fam in families:
        for port in (80, 443):
            verdict = ""
            for rule in parsed_rules:
                if rule["family"] != fam:
                    continue
                if rule["unknown_profile"]:
                    if rule["action"] in ("ALLOW", "LIMIT"):
                        verdict = "indeterminate"
                        break
                    continue
                if port not in rule["ports"]:
                    continue
                if rule["unconditional"]:
                    verdict = "allowed" if rule["action"] in ("ALLOW", "LIMIT") else "blocked"
                    break
                if rule["action"] in ("ALLOW", "LIMIT"):
                    verdict = "indeterminate"
                    break
            if not verdict:
                if fam == 6 and not saw_v6 and outcomes.get((4, port)) == "allowed":
                    verdict = "indeterminate"
                elif default_incoming in ("deny", "reject"):
                    verdict = "blocked"
                else:
                    verdict = "allowed"
            outcomes[(fam, port)] = verdict

    blocked = sorted({port for (_, port), state in outcomes.items() if state == "blocked"})
    if blocked:
        port_list = ", ".join(f"{p}/tcp" for p in blocked)
        allow_cmds = " && ".join(f"sudo ufw allow {p}/tcp" for p in blocked)
        v6_only = all(outcomes.get((4, p)) == "allowed" for p in blocked if 4 in families) and (
            6 in families
        )
        scope_zh = "（IPv6 AAAA 解析对应的 UFW v6 规则未放行）" if v6_only else ""
        scope_en = " (UFW IPv6 rules missing for AAAA record)" if v6_only else ""
        return UfwReport(
            state="blocked",
            reason="ports_blocked",
            default_incoming=default_incoming,
            blocked_ports=tuple(blocked),
            zh=(
                f"检测到 UFW 已启用且默认入站策略为 {default_incoming}，当前未放行或已阻断入站 TCP "
                f"{port_list}{scope_zh}。自动签发和访问公网 HTTPS 需要公网可达 TCP 80/443；"
                f"请先确认并执行 `{allow_cmds}`（安装器不会擅自修改防火墙），"
                "同时核对云厂商安全组/云防火墙已放行 TCP 80/443 且公网 DNS A/AAAA 记录指向预期入口"
            ),
            en=(
                f"UFW is active with default incoming policy '{default_incoming}' and blocks "
                f"inbound TCP {port_list}{scope_en}. Managed HTTPS requires public inbound TCP "
                f"80/443; run `{allow_cmds}` if appropriate (installer never modifies firewall "
                "rules), and also verify cloud security groups/firewall and public DNS A/AAAA"
            ),
        )
    if any(state == "indeterminate" for state in outcomes.values()):
        return UfwReport(
            state="indeterminate",
            reason="conditional_rules",
            default_incoming=default_incoming,
            blocked_ports=(),
            zh=(
                "UFW 预检限制：检测到按来源网段、网卡或自定义应用限制的规则，无法静态确认公网任意来源的 "
                "TCP 80/443 是否均可达；请结合实际网络、云防火墙及公网 DNS 核对（安装器不会修改防火墙）。"
            ),
            en=(
                "UFW precheck limitation: detected interface-, subnet- or custom-profile-scoped "
                "UFW rules, so global TCP 80/443 reachability cannot be confirmed statically; "
                "verify host firewall, cloud security groups and DNS (installer never modifies "
                "firewall rules)."
            ),
        )
    return UfwReport(
        state="clear",
        reason="allowed",
        default_incoming=default_incoming,
        blocked_ports=(),
        zh=(
            "UFW 预检通过：本机 UFW 已放行入站 TCP 80/443；"
            "仍请确认云厂商安全组/外部防火墙已放行 TCP 80/443 且公网 DNS 解析正确。"
        ),
        en=(
            "UFW precheck passed: UFW allows inbound TCP 80/443; still confirm cloud security "
            "groups/external firewalls and public DNS."
        ),
    )


def check_ufw(addresses=()):
    report = inspect_ufw(addresses)
    if report.state == "blocked":
        raise UfwBlockedError(
            report.zh,
            report.en,
            blocked_ports=report.blocked_ports,
            default_incoming=report.default_incoming or "deny",
        )
    print(report.message(), flush=True)
    return report


def local_dns_addresses(name):
    if not name:
        return []
    try:
        ip = ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        pass
    else:
        return [str(ip)]
    try:
        rows = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    except OSError:
        return []
    seen = sorted({str(ipaddress.ip_address(row[4][0])) for row in rows if row[4]})
    return seen


def precheck(name, active):
    addresses = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    require(
        addresses and all(ipaddress.ip_address(row[4][0]).is_global for row in addresses),
        "请检查域名的公网 A/AAAA 解析",
    )
    if not active:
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
    check_ufw(addresses)


def preview(entry):
    value, auto = entry
    port = host.ports(host.public_config())[0]
    print(
        host.say(
            f"Web 上游 http://127.0.0.1:{port}，访问方式 {value or '仅本机'}",
            f"Web upstream http://127.0.0.1:{port}, access mode {value or 'local only'}",
        ),
        flush=True,
    )
    managed = owned()
    if auto:
        print(
            host.say(
                "将使用专用 Caddy 服务自动签发和续期，请确认 DNS 指向本机（或已正确回源的合法代理）且公网可达 TCP 80/443",
                "Managed Caddy will issue and renew TLS certificates; confirm DNS and public "
                "inbound TCP 80/443 (or a properly upstreamed CDN/proxy)",
            ),
            flush=True,
        )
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
        print(
            host.say(
                "将停用安装器管理的 HTTPS 服务",
                "Disabling installer-managed HTTPS service",
            ),
            flush=True,
        )
    if not auto:
        print(
            host.say(
                "外部网关由持有者维护，需要停止公网访问时请同时关闭外部转发",
                "External gateways remain managed by the operator; close external forwarding "
                "as well when disabling public access",
            ),
            flush=True,
        )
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


class ProbeFailure(RuntimeError):
    """Classified HTTP/HTTPS probe failure without exposing sensitive headers or payloads."""

    def __init__(
        self,
        *,
        category,
        stage,
        url,
        path,
        expected_status,
        http_status=None,
        detail="",
    ):
        self.category = category
        self.stage = stage
        self.url = url
        self.path = path
        self.expected_status = expected_status
        self.http_status = http_status
        self.detail = sanitize_text(detail, limit=180)
        self.detail_ascii = sanitize_text(detail, limit=180, ascii_only=True)
        zh, en = self._describe()
        self.zh = zh
        self.en = en
        super().__init__(host.say(zh, en))

    def _describe(self):
        if self.category == "http_502":
            return (
                f"阶段=HTTP 反向代理网关错误（http_502），GET {self.url} 返回 HTTP 502"
                f"（预期 HTTP {self.expected_status}），公网代理/CDN/旧隧道未能正常回源到本机 Web",
                f"stage=bad_gateway (http_502), GET {self.url} returned HTTP 502 "
                f"(expected HTTP {self.expected_status}); upstream proxy/CDN/stale tunnel "
                "did not reach this host's Web service",
            )
        if self.category == "http_status":
            return (
                f"阶段=HTTP 同站响应状态异常（http_status），GET {self.url} 返回 HTTP "
                f"{self.http_status}（预期 HTTP {self.expected_status}），请检查同站转发与回源配置",
                f"stage=unexpected_http_status (http_status), GET {self.url} returned HTTP "
                f"{self.http_status} (expected HTTP {self.expected_status}); check reverse-proxy "
                "forwarding and upstream origin",
            )
        if self.category == "capability_mismatch":
            return (
                f"阶段=同站接口校验失败（capability_mismatch），GET {self.url} 返回 HTTP 200 "
                "但游客权限响应与当前实例不符（可能命中了其他站点、旧服务或代理拦截页）",
                f"stage=application_mismatch (capability_mismatch), GET {self.url} returned "
                "HTTP 200 but the anonymous capability payload did not match Fertile (possibly "
                "routed to another site or proxy interstitial)",
            )
        if self.category == "tls_handshake":
            suffix_zh = f"（{self.detail}）" if self.detail else ""
            suffix_en = f" ({self.detail_ascii})" if self.detail_ascii else ""
            return (
                f"阶段=TLS 握手或证书签发失败（tls_handshake），探测 {self.url} 未完成 TLS 握手"
                f"{suffix_zh}",
                f"stage=tls_handshake, TLS handshake or certificate issuance not ready for "
                f"{self.url}{suffix_en}",
            )
        if self.category == "connection_timeout":
            suffix_zh = f"（{self.detail}）" if self.detail else ""
            suffix_en = f" ({self.detail_ascii})" if self.detail_ascii else ""
            return (
                f"阶段=TCP 连接超时或不可达（connection_timeout），连接 {self.url} 超时{suffix_zh}",
                f"stage=connection_timeout, timed out connecting to {self.url}{suffix_en}",
            )
        if self.category == "connection_refused":
            suffix_zh = f"（{self.detail}）" if self.detail else ""
            suffix_en = f" ({self.detail_ascii})" if self.detail_ascii else ""
            return (
                f"阶段=TCP 连接被拒绝或重置（connection_refused），连接 {self.url} 失败{suffix_zh}",
                f"stage=connection_refused, connection refused or reset for {self.url}{suffix_en}",
            )
        if self.category == "dns_resolution":
            suffix_zh = f"（{self.detail}）" if self.detail else ""
            suffix_en = f" ({self.detail_ascii})" if self.detail_ascii else ""
            return (
                f"阶段=DNS 解析失败（dns_resolution），无法解析 {self.url}{suffix_zh}",
                f"stage=dns_resolution, failed to resolve {self.url}{suffix_en}",
            )
        suffix_zh = f"（{self.detail}）" if self.detail else ""
        suffix_en = f" ({self.detail_ascii})" if self.detail_ascii else ""
        return (
            f"阶段=HTTP 协议通信失败（http_protocol），请求 {self.url} 异常{suffix_zh}",
            f"stage=http_protocol, HTTP protocol failure while probing {self.url}{suffix_en}",
        )


def check_browser(value, port, *, timeout=6):
    checks = [("/", 200), ("/api/v1/me/capabilities", 200)]
    if value:
        checks.append(("/manage/production/", 401))
    parsed = urlsplit(value) if value else None
    for path, expected in checks:
        target_url = f"{value}{path}" if value else f"http://127.0.0.1:{port}{path}"
        client = (
            HTTPSConnection(parsed.hostname or "", parsed.port, timeout=timeout)
            if parsed is not None
            else HTTPConnection("127.0.0.1", port, timeout=timeout)
        )
        try:
            client.request("GET", path, headers={"Origin": value} if value else {})
            with client.getresponse() as response:
                status = response.status
                if status != expected:
                    raise ProbeFailure(
                        category="http_502" if status == 502 else "http_status",
                        stage="http_response",
                        url=target_url,
                        path=path,
                        expected_status=expected,
                        http_status=status,
                    )
                if path == "/api/v1/me/capabilities":
                    raw = response.read(65536)
                    try:
                        data = json.loads(raw)
                    except (UnicodeDecodeError, ValueError) as error:
                        raise ProbeFailure(
                            category="capability_mismatch",
                            stage="http_application",
                            url=target_url,
                            path=path,
                            expected_status=expected,
                            http_status=status,
                            detail="non-JSON capabilities payload",
                        ) from error
                    if not (
                        isinstance(data, dict)
                        and data.get("subject") == "anonymous"
                        and data.get("products") == []
                        and "csrf_token" not in data
                    ):
                        raise ProbeFailure(
                            category="capability_mismatch",
                            stage="http_application",
                            url=target_url,
                            path=path,
                            expected_status=expected,
                            http_status=status,
                            detail="unexpected capabilities schema",
                        )
        except ProbeFailure:
            raise
        except ssl.SSLCertVerificationError as error:
            _mark_error(error, _fertile_url=target_url, _fertile_path=path)
            raise
        except ssl.SSLError as error:
            raise ProbeFailure(
                category="tls_handshake",
                stage="tls_handshake",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=str(error),
            ) from error
        except socket.gaierror as error:
            raise ProbeFailure(
                category="dns_resolution",
                stage="dns",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=str(error),
            ) from error
        except TimeoutError as error:
            raise ProbeFailure(
                category="connection_timeout",
                stage="tcp_connect",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=str(error) or "timed out",
            ) from error
        except ConnectionError as error:
            raise ProbeFailure(
                category="connection_refused",
                stage="tcp_connect",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=str(error),
            ) from error
        except OSError as error:
            category = (
                "connection_refused"
                if error.errno in (errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED)
                else "connection_timeout"
            )
            raise ProbeFailure(
                category=category,
                stage="tcp_connect",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=str(error),
            ) from error
        except HTTPException as error:
            raise ProbeFailure(
                category="http_protocol",
                stage="http_protocol",
                url=target_url,
                path=path,
                expected_status=expected,
                detail=error.__class__.__name__,
            ) from error
        finally:
            client.close()


def wait_browser(value, port, seconds):
    started = time.monotonic()
    deadline = started + seconds
    attempt = 0
    last_report = -float(PROGRESS_INTERVAL)
    last_key = None
    if value:
        print(
            host.say(
                f"验证阶段 [公网 HTTPS 探测]：正在验证 {value}（依次核验 TCP 连接、TLS 证书握手与同站 "
                f"HTTP 响应，超时上限 {seconds} 秒）...",
                f"Verification stage [public HTTPS probe]: checking {value} (TCP connect, TLS "
                f"handshake and same-origin HTTP responses; timeout limit {seconds}s)...",
            ),
            flush=True,
        )
    while True:
        attempt += 1
        try:
            check_browser(value, port)
            return
        except ssl.SSLCertVerificationError:
            raise
        except (ProbeFailure, OSError, HTTPException, ValueError) as error:
            now = time.monotonic()
            if now >= deadline:
                if isinstance(error, ProbeFailure):
                    raise error
                raise RuntimeError(f"入口验证失败 {sanitize_text(error)}") from error
            if value:
                elapsed = int(max(0.0, now - started))
                key = (
                    (error.category, error.http_status, error.path)
                    if isinstance(error, ProbeFailure)
                    else (error.__class__.__name__, None, None)
                )
                if key != last_key or now - last_report >= PROGRESS_INTERVAL:
                    summary_zh = (
                        error.zh if isinstance(error, ProbeFailure) else sanitize_text(error)
                    )
                    summary_en = (
                        error.en
                        if isinstance(error, ProbeFailure)
                        else sanitize_text(error, ascii_only=True)
                    )
                    print(
                        host.say(
                            f"公网 HTTPS 验证等待中（已等待 {elapsed}/{seconds} 秒，第 {attempt} 次探测）："
                            f"{summary_zh}，继续重试...",
                            f"Waiting for public HTTPS ({elapsed}/{seconds}s elapsed, probe "
                            f"#{attempt}): {summary_en}; retrying...",
                        ),
                        flush=True,
                    )
                    last_report = now
                    last_key = key
            time.sleep(min(POLL_INTERVAL, max(0.0, deadline - time.monotonic())))


def caddy_journal_excerpt():
    """Collect a short, redacted summary of recent fertile-https warnings/errors."""
    try:
        result = subprocess.run(
            ["journalctl", "--no-pager", "-n", "25", "-u", UNIT.name, "-o", "cat"],
            env=host.SAFE,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "", ""
    if result.returncode != 0 or not result.stdout.strip():
        return "", ""
    candidates = []
    for raw in result.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        lower = line.lower()
        if any(word in lower for word in CADDY_HINT_WORDS):
            candidates.append(line)
    selected = candidates[-2:] if candidates else [result.stdout.strip().splitlines()[-1]]
    deduped = list(dict.fromkeys(selected))
    joined = " | ".join(deduped)
    return sanitize_text(joined, limit=220), sanitize_text(joined, limit=220, ascii_only=True)


def current_origin():
    path = host.ROOT / "config/runtime.env"
    if not os.path.lexists(path):
        return ""
    return read_settings(path).get("WEB_PUBLIC_ORIGIN", "")


def status_file():
    return SITE.with_name("public-access.json")


def save_access_status(record):
    path = status_file()
    parent = path.parent
    if not parent.exists() or parent.is_symlink():
        return
    if os.geteuid() == 0:
        host.save(path, record)
        return
    if parent.stat().st_uid != os.getuid():
        return
    payload = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=parent, delete=False) as out:
        out.write(payload)
        os.fchmod(out.fileno(), 0o644)
        out.flush()
    os.replace(out.name, path)


def load_access_status():
    path = status_file()
    try:
        if not os.path.lexists(path) or path.is_symlink() or path.stat().st_size > 32768:
            return None
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None


def _is_loopback_ip(addr):
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return False


def loopback_violations(ports):
    """Inspect /proc/net/tcp{,6} and return any non-loopback TCP_LISTEN sockets on ``ports``."""
    watched = {int(p) for p in ports}
    violations: set[str] = set()
    for proc_path, v6 in ((Path("/proc/net/tcp"), False), (Path("/proc/net/tcp6"), True)):
        try:
            lines = proc_path.read_text(encoding="ascii", errors="ignore").splitlines()[1:]
        except OSError:
            continue
        for row in lines:
            cols = row.split()
            if len(cols) < 4 or cols[3] != "0A":
                continue
            addr_hex, _, port_hex = cols[1].partition(":")
            try:
                local_port = int(port_hex, 16)
            except ValueError:
                continue
            if local_port not in watched:
                continue
            try:
                if not v6 and len(addr_hex) == 8:
                    raw = struct.pack("=I", int(addr_hex, 16))
                    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.IPv4Address(raw)
                elif v6 and len(addr_hex) == 32:
                    raw = b"".join(
                        struct.pack("=I", int(addr_hex[idx : idx + 8], 16))
                        for idx in range(0, 32, 8)
                    )
                    ip = ipaddress.IPv6Address(raw)
                else:
                    continue
            except ValueError:
                continue
            if not _is_loopback_ip(ip):
                rendered = f"[{ip}]:{local_port}" if ip.version == 6 else f"{ip}:{local_port}"
                violations.add(rendered)
    return sorted(violations)


def is_loopback_only(ports):
    return not loopback_violations(ports)


def verify_loopback_only(ports):
    bad = loopback_violations(ports)
    require(
        not bad,
        f"内部服务端口必须仅监听本机回环地址（127.0.0.1 / ::1），检测到非回环监听：{', '.join(bad)}",
    )


def print_login_guidance(value, port):
    if value:
        print(
            host.say(
                "下一步登录与配置路径（请勿混淆生产机管理密钥与第三方凭据）：\n"
                f"  1. 打开 {value} ，通过「首页 → 管理 → 生产机管理密钥」输入本机生成的生产机管理密钥登录；\n"
                "  2. 登录成功后，进入「数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据」配置第三方连接与凭据。",
                "Next steps for sign-in and credentials (do not confuse the production admin key "
                "with third-party credentials):\n"
                f'  1. Open {value} and sign in via "Home -> Manage -> Production Admin Key";\n'
                '  2. After signing in, open "Data & Ops -> Integration Settings -> Manage '
                'Production Host -> Connections & Credentials" to configure third-party '
                "connections and credentials.",
            ),
            flush=True,
        )
    else:
        print(
            host.say(
                f"当前保持仅本机访问（Web http://127.0.0.1:{port}/ ，主机配置 http://127.0.0.1:8091/ ，均仅监听回环地址）。",
                f"Active access is local-only (Web http://127.0.0.1:{port}/, host setup "
                "http://127.0.0.1:8091/, loopback-only).",
            ),
            flush=True,
        )


def configure(entry, port):
    value, auto = entry
    previous = current_origin()
    if previous:
        origin(previous)
    if auto:
        print(
            host.say(
                "验证阶段 [准备受管 Caddy]：校验服务单元与 Caddy 软件包...",
                "Verification stage [prepare Caddy]: checking managed unit and Caddy package...",
            ),
            flush=True,
        )
        prepare()
    before = SITE.read_bytes() if SITE.exists() else None
    if before is not None:
        prev_host = urlsplit(previous).hostname if previous else None
        require(
            prev_host and before in (site(prev_host, port), legacy_site(prev_host, port)),
            "受管站点与实例不一致，请先核查 Caddyfile、WEB_PORT 和 WEB_PUBLIC_ORIGIN",
        )
    after = site(value[8:], port) if auto else None
    changed = value != previous
    publishing = False
    try:
        if changed:
            print(
                host.say(
                    "验证阶段 [更新 Web 来源]：将仅重启 Web 并校验本机回环就绪（上限 45 秒），浏览器需重新登录",
                    "Verification stage [update Web origin]: restarting Web only and verifying "
                    "loopback readiness (timeout 45s); browsers must sign in again",
                ),
                flush=True,
            )
            host.helper("origin", value)
            trx.systemctl("restart", "fertile-web.service")
            wait_browser("", port, 45)
        if before != after:
            publishing = True
            if after is not None:
                print(
                    host.say(
                        "验证阶段 [启动 fertile-https]：校验 Caddyfile 并启动受管 HTTPS 服务...",
                        "Verification stage [start fertile-https]: validating Caddyfile and "
                        "starting managed HTTPS service...",
                    ),
                    flush=True,
                )
            publish(after)
        elif auto:
            trx.systemctl("enable", "--now", UNIT.name)
        if value:
            wait_browser(value, port, 180 if auto else 10)
    except Exception as error:
        caddy_zh, caddy_en = caddy_journal_excerpt() if auto else ("", "")
        try:
            if publishing:
                publish(before)
        finally:
            if changed:
                host.helper("origin", previous)
                trx.systemctl("restart", "fertile-web.service")
        _mark_error(
            error,
            _fertile_rolled_back=bool(publishing or changed),
            _fertile_previous_origin=previous,
            _fertile_caddy_zh=caddy_zh,
            _fertile_caddy_en=caddy_en,
        )
        raise
    save_access_status(
        {
            "schema": 1,
            "state": "ready" if value else "local_only",
            "configured_origin": value,
            "mode": "managed_caddy" if auto else ("external_origin" if value else "local_only"),
            "last_failure": None,
            "updated_at": datetime.now(UTC).isoformat(),
        }
    )
    print(
        host.say(
            f"访问入口已验证 {value or '仅本机'}",
            f"Access entry verified: {value or 'local only'}",
        ),
        flush=True,
    )
    print_login_guidance(value, port)


class AccessPending(RuntimeError):
    """Local services passed their check; only the public entry needs a retry."""


def retry_command(entry):
    value, auto = entry
    if auto:
        return f"sudo fertile access --domain {value[8:]}"
    if value:
        return f"sudo fertile access --public-origin {value}"
    return "sudo fertile access --local-only"


def classify_error(error, entry, port):
    value, auto = entry
    default_url = f"{value}/" if value else f"http://127.0.0.1:{port}/"
    if isinstance(error, UfwBlockedError):
        return {
            "category": "ufw_blocked",
            "stage": "ufw_precheck",
            "failed_url": default_url,
            "http_status": None,
            "headline_zh": error.zh,
            "headline_en": error.en,
            "summary": sanitize_text(error.zh, limit=220),
            "summary_en": sanitize_text(error.en, limit=220, ascii_only=True),
        }
    if isinstance(error, host.AptLockTimeout):
        text_zh = sanitize_text(error, limit=220)
        text_en = sanitize_text(error, limit=220, ascii_only=True)
        return {
            "category": "package_lock",
            "stage": "package_install",
            "failed_url": default_url,
            "http_status": None,
            "headline_zh": text_zh,
            "headline_en": text_en,
            "summary": text_zh,
            "summary_en": text_en,
        }
    if isinstance(error, ssl.SSLCertVerificationError):
        failed_url = getattr(error, "_fertile_url", default_url)
        raw_en = sanitize_text(error, limit=180, ascii_only=True)
        if "CERTIFICATE_VERIFY_FAILED" not in raw_en:
            raw_en = (
                f"CERTIFICATE_VERIFY_FAILED ({raw_en})" if raw_en else "CERTIFICATE_VERIFY_FAILED"
            )
        raw_zh = sanitize_text(error, limit=180)
        if "CERTIFICATE_VERIFY_FAILED" not in raw_zh:
            raw_zh = (
                f"CERTIFICATE_VERIFY_FAILED（{raw_zh}）" if raw_zh else "CERTIFICATE_VERIFY_FAILED"
            )
        return {
            "category": "tls_handshake",
            "stage": "tls_handshake",
            "failed_url": failed_url,
            "http_status": None,
            "headline_zh": f"阶段=TLS 证书校验失败（tls_handshake），路径={failed_url}，摘要={raw_zh}",
            "headline_en": (f"stage=tls_handshake, url={failed_url}, detail={raw_en}"),
            "summary": f"TLS 证书校验失败（{failed_url}）：{raw_zh}",
            "summary_en": f"TLS certificate verification failed ({failed_url}): {raw_en}",
        }
    if isinstance(error, ProbeFailure):
        status_zh = f"，状态码=HTTP {error.http_status}" if error.http_status is not None else ""
        status_en = f", status=HTTP {error.http_status}" if error.http_status is not None else ""
        return {
            "category": error.category,
            "stage": error.stage,
            "failed_url": error.url,
            "http_status": error.http_status,
            "headline_zh": f"{error.zh}（路径={error.url}{status_zh}）",
            "headline_en": f"{error.en} (url={error.url}{status_en})",
            "summary": sanitize_text(error.zh, limit=220),
            "summary_en": sanitize_text(error.en, limit=220, ascii_only=True),
        }
    text_zh = sanitize_text(error, limit=220)
    text_en = sanitize_text(error, limit=220, ascii_only=True)
    stage = (
        "caddy_prepare" if auto and isinstance(error, subprocess.SubprocessError) else "precheck"
    )
    return {
        "category": stage,
        "stage": stage,
        "failed_url": default_url,
        "http_status": None,
        "headline_zh": text_zh,
        "headline_en": text_en,
        "summary": text_zh,
        "summary_en": text_en,
    }


def apply(entry):
    if entry is None:
        return
    require((host.ROOT / "secrets/production.enabled").is_file(), "请先初始化生产机")
    port = host.ports(host.public_config())[0]
    verify_loopback_only((port, 8091))
    wait_browser("", port, 45)
    previous = current_origin()
    try:
        configure(entry, preview(entry))
    except Exception as error:
        wait_browser("", port, 45)
        verify_loopback_only((port, 8091))
        effective = (
            current_origin() or previous
            if not os.path.lexists(host.ROOT / "config/runtime.env")
            else current_origin()
        )
        rolled_back = bool(getattr(error, "_fertile_rolled_back", False))
        caddy_zh = getattr(error, "_fertile_caddy_zh", "")
        caddy_en = getattr(error, "_fertile_caddy_en", "")
        diag = classify_error(error, entry, port)
        command = retry_command(entry)
        summary_zh = diag["summary"] + (f"；Caddy 日志：{caddy_zh}" if caddy_zh else "")
        save_access_status(
            {
                "schema": 1,
                "state": "ready" if effective else "rolled_back",
                "configured_origin": effective,
                "mode": (
                    "managed_caddy"
                    if effective and SITE.is_file()
                    else ("external_origin" if effective else "local_only")
                ),
                "last_failure": {
                    "attempted_origin": entry[0],
                    "attempted_mode": (
                        "managed_caddy"
                        if entry[1]
                        else ("external_origin" if entry[0] else "local_only")
                    ),
                    "effective_origin": effective,
                    "rolled_back": rolled_back,
                    "category": diag["category"],
                    "stage": diag["stage"],
                    "failed_url": diag["failed_url"],
                    "http_status": diag["http_status"],
                    "summary": sanitize_text(summary_zh, limit=240),
                    "summary_en": sanitize_text(
                        diag["summary_en"] + (f"; Caddy: {caddy_en}" if caddy_en else ""),
                        limit=240,
                        ascii_only=True,
                    ),
                    "retry_command": command,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        effective_zh = (
            f"保留原有公网入口 {effective}（本机 http://127.0.0.1:{port}/ 与 127.0.0.1:8091 仅回环监听）"
            if effective
            else f"仅本机（http://127.0.0.1:{port}/ 与 http://127.0.0.1:8091/ 仅监听回环地址）"
        )
        effective_en = (
            f"retained previous public origin {effective} (local 127.0.0.1:{port} and "
            "127.0.0.1:8091 remain loopback-only)"
            if effective
            else f"local-only (http://127.0.0.1:{port}/ and http://127.0.0.1:8091/ listen on "
            "loopback only)"
        )
        rollback_zh = (
            f"已回滚本次公网入口变更，当前生效访问方式：{effective_zh}。"
            if rolled_back
            else f"未变更原有入口配置，当前生效访问方式：{effective_zh}。"
        )
        rollback_en = (
            f"rolled back public entry changes; active access: {effective_en}."
            if rolled_back
            else f"existing entry configuration kept unchanged; active access: {effective_en}."
        )
        hostname = urlsplit(entry[0]).hostname if entry[0] else ""
        local_ips = local_dns_addresses(hostname) if hostname else []
        dns_zh = f"本机当前解析 {hostname} -> {', '.join(local_ips)}；" if local_ips else ""
        dns_en = f"local resolver sees {hostname} -> {', '.join(local_ips)}; " if local_ips else ""
        extra_zh = []
        extra_en = []
        if caddy_zh:
            extra_zh.append(f"Caddy 诊断（已脱敏）：{caddy_zh}。")
            extra_en.append(f"Caddy diagnostic (redacted): {caddy_en}.")
        extra_zh.append(f"回滚与当前入口：{rollback_zh}")
        extra_en.append(f"Rollback & active access: {rollback_en}")
        if diag["category"] in (
            "connection_timeout",
            "connection_refused",
            "tls_handshake",
            "http_502",
            "http_status",
            "capability_mismatch",
            "dns_resolution",
            "http_protocol",
        ):
            extra_zh.append(
                f"DNS 与代理解析提示：{dns_zh}请对比本机与外部公共/权威 DNS 解析结果，"
                "核查域名 NS 切换缓存、旧 DNS 区同名 Cloudflare Tunnel 残留记录、"
                "外部反向代理/CDN 回源配置及防火墙 TCP 80/443 入站策略"
                "（合法 CDN 或反向代理配置受支持，不会因解析差异被直接判错，仅需确保正确回源到当前主机）。"
            )
            extra_en.append(
                f"DNS & proxy hint: {dns_en}compare local vs external public/authoritative DNS "
                "answers, and check NS switch caches, stale Cloudflare Tunnel records in old "
                "DNS zones, CDN/reverse-proxy upstream settings and inbound TCP 80/443 firewall "
                "rules (legitimate CDN/proxy setups are supported when upstreamed to this host)."
            )
        zh_lines = [
            f"本机服务：已就绪，http://127.0.0.1:{port} 通过检查，数据、配置和管理密钥保持不变。",
            f"公网入口：{entry[0] or '仅本机'} 未就绪，{diag['headline_zh']}。",
            *extra_zh,
            f"恢复：核查 DNS、端口、网关和证书，或等待系统更新结束后原地执行 {command}，"
            "再运行 sudo fertile doctor。无需重装或重置管理密钥，也可改用 --local-only",
        ]
        en_lines = [
            f"Local services: ready, http://127.0.0.1:{port} passed; data, configuration "
            "and admin keys are unchanged.",
            f"Public entry: {entry[0] or 'local only'} is not ready: {diag['headline_en']}.",
            *extra_en,
            f"Recovery: check DNS, ports, gateway and certificates, or wait for system "
            f"updates to finish, then run {command} in place and sudo fertile doctor. "
            "No reinstall or admin key reset is needed; --local-only is also available",
        ]
        raise AccessPending(host.say("\n".join(zh_lines), "\n".join(en_lines))) from error


def _https_unit_state():
    if not os.path.lexists(UNIT) and not SITE.is_file():
        return "not_installed"
    try:
        out = subprocess.check_output(
            ["/usr/bin/systemctl", "show", "--value", "-p", "ActiveState", UNIT.name],
            env=host.SAFE,
            text=True,
            timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out or "unknown"


def public_status(port=None, *, probe_public=True):
    """Return structured, redacted public HTTPS entry status distinct from local health."""
    web_port = host.ports(host.public_config())[0] if port is None else port
    configured = current_origin()
    managed_site = SITE.is_file()
    mode = (
        "managed_caddy"
        if configured and managed_site
        else ("external_origin" if configured else "local_only")
    )
    https_service = _https_unit_state()
    saved = load_access_status()
    raw_failure = saved.get("last_failure") if isinstance(saved, dict) else None
    last_failure = (
        raw_failure
        if isinstance(raw_failure, dict) and raw_failure.get("effective_origin", "") == configured
        else None
    )
    probe = None
    if configured and probe_public:
        try:
            check_browser(configured, web_port, timeout=3)
        except Exception as error:
            diag = classify_error(error, (configured, managed_site), web_port)
            probe = {
                "ok": False,
                "category": diag["category"],
                "stage": diag["stage"],
                "http_status": diag["http_status"],
                "failed_url": diag["failed_url"],
                "summary": diag["summary"],
                "summary_en": diag["summary_en"],
            }
        else:
            probe = {
                "ok": True,
                "category": "ok",
                "stage": "verified",
                "http_status": 200,
                "failed_url": None,
                "summary": None,
                "summary_en": None,
            }
    if not configured:
        state = "rolled_back" if last_failure else "local_only"
    elif (mode == "managed_caddy" and https_service not in ("active", "reloading")) or (
        probe is not None and not probe["ok"]
    ):
        state = "degraded"
    else:
        state = "ready"
    return {
        "state": state,
        "mode": mode,
        "configured_origin": configured,
        "local_web_url": f"http://127.0.0.1:{web_port}/",
        "local_setup_url": (
            "http://127.0.0.1:8091/"
            if os.path.lexists(host.ROOT / "secrets/host-setup.enabled")
            else None
        ),
        "https_service": https_service,
        "probe": probe,
        "last_failure": last_failure,
    }


def format_status_lines(info, *, local_healthy=True, loopback_only=True):
    """Render concise bilingual lines separating local loopback health from public HTTPS."""
    local_url = info["local_web_url"]
    setup_url = info["local_setup_url"]
    setup_zh = f"，主机配置 {setup_url}" if setup_url else ""
    setup_en = f", host setup {setup_url}" if setup_url else ""
    loop_zh = "仅回环监听" if loopback_only else "存在非回环监听（请立即核查）"
    loop_en = "loopback-only" if loopback_only else "NON-LOOPBACK LISTENER DETECTED"
    health_zh = "健康" if local_healthy else "未就绪（请核查本机服务）"
    health_en = "healthy" if local_healthy else "not ready (check local services)"
    line_local = host.say(
        f"本机服务：{health_zh}（Web {local_url}{setup_zh}，{loop_zh}）",
        f"Local services: {health_en} (Web {local_url}{setup_en}, {loop_en})",
    )
    state = info["state"]
    failure = info.get("last_failure")
    configured = info["configured_origin"]
    if state == "local_only":
        line_public = host.say(
            "公网 HTTPS：未启用（仅本机模式；需要公网域名时可执行 sudo fertile access --domain <域名>）",
            "Public HTTPS: disabled (local-only mode; run sudo fertile access --domain <domain> "
            "when ready)",
        )
    elif state == "rolled_back" and isinstance(failure, dict):
        code = f" / HTTP {failure['http_status']}" if failure.get("http_status") is not None else ""
        cat = failure.get("category", "error")
        attempted = failure.get("attempted_origin") or "公网入口"
        retry = failure.get("retry_command") or "sudo fertile access"
        summary_zh = failure.get("summary") or ""
        summary_en = failure.get("summary_en") or sanitize_text(summary_zh, ascii_only=True)
        line_public = host.say(
            f"公网 HTTPS：未启用（上次尝试 {attempted} 失败已回滚 [{cat}{code}]：{summary_zh}；"
            f"重试：{retry}）",
            f"Public HTTPS: disabled (last attempt {attempted} failed and rolled back "
            f"[{cat}{code}]: {summary_en}; retry: {retry})",
        )
    elif state == "ready":
        svc = (
            f"，{UNIT.name}={info['https_service']}"
            if info["mode"] == "managed_caddy"
            else "，外部网关"
        )
        svc_en = (
            f", {UNIT.name}={info['https_service']}"
            if info["mode"] == "managed_caddy"
            else ", external origin"
        )
        note_zh = ""
        note_en = ""
        if isinstance(failure, dict) and failure.get("attempted_origin") not in ("", configured):
            prev_try = failure.get("attempted_origin")
            prev_cat = failure.get("category", "error")
            note_zh = f"；上次切换 {prev_try} 失败已回滚 [{prev_cat}]，已保留当前入口"
            note_en = f"; last switch to {prev_try} failed [{prev_cat}] and rolled back to current"
        line_public = host.say(
            f"公网 HTTPS：已启用且正常（{configured}{svc}{note_zh}）",
            f"Public HTTPS: enabled and ready ({configured}{svc_en}{note_en})",
        )
    else:
        probe = info.get("probe") or {}
        cat = probe.get("category") or "https_service"
        code = f" / HTTP {probe['http_status']}" if probe.get("http_status") is not None else ""
        detail_zh = probe.get("summary") or f"{UNIT.name}={info['https_service']}"
        detail_en = (
            probe.get("summary_en")
            or (f"{UNIT.name}={info['https_service']}" if not probe.get("summary") else "")
            or sanitize_text(detail_zh, ascii_only=True)
        )
        retry = retry_command((configured, info["mode"] == "managed_caddy"))
        line_public = host.say(
            f"公网 HTTPS：异常（已配置 {configured}，{UNIT.name}={info['https_service']}，"
            f"当前探测未通过 [{cat}{code}]：{detail_zh}；核查后可执行 {retry}）",
            f"Public HTTPS: degraded (configured {configured}, {UNIT.name}={info['https_service']}, "
            f"probe failed [{cat}{code}]: {detail_en}; retry with {retry})",
        )
    return [line_local, line_public]
