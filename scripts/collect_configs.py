#!/usr/bin/env python3
"""Collect device configs from the EVE-NG lab through the node consoles.

What it does (read-only on the devices):
  1. Logs in to the EVE-NG API and reads the console address (telnet://host:port) of each node.
  2. Cisco (vIOS / vIOS-L2): `show running-config` -> configs/cisco/<host>.txt
  3. FortiGate: disables console paging (`set output standard`, the only config change),
     then runs a fixed list of `show` commands -> configs/fortigate/<host>.txt
  4. Linux: reads the service config files without comment lines -> linux/
  5. Grafana: exports the NOC dashboard -> grafana/noc-dashboard.json
  6. Runs scripts/sanitize.sh on configs/, linux/ and grafana/.

Credentials are never stored in this file. They come from environment variables or are
asked interactively (hidden input). Nothing secret is printed or logged.

Usage:
  python scripts/collect_configs.py --eve <EVE_IP> --list
  python scripts/collect_configs.py --eve <EVE_IP> --lab "/<folder>/<lab>.unl"
  python scripts/collect_configs.py --eve <EVE_IP> --lab "/<lab>.unl" --only cisco,fortigate

Credentials are read from environment variables, then from scripts/credentials.local
(KEY=VALUE lines, git-ignored), and anything still missing is prompted for:
  EVE_USER, EVE_PASS                EVE-NG web login
  CISCO_USER, CISCO_PASS            console login, only if the console line asks for one
  CISCO_ENABLE                      enable secret
  FGT_USER, FGT_PASS                FortiGate admin login
  LINUX_USER, LINUX_PASS            Linux login (the password is also used for sudo)
  GRAFANA_URL, GRAFANA_USER, GRAFANA_PASS
"""

from __future__ import annotations

import argparse
import base64
import getpass
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CISCO_NODES = ["ISP-R", "HQ-BR1", "HQ-BR2", "DSW1", "DSW2", "ASW1", "BR-SW"]
FORTIGATE_NODES = ["FGT-HQ", "FGT-BR"]
LINUX_NODE = "Linux"

FGT_SHOW = [
    "show system interface",
    "show router static",
    "show firewall address",
    "show firewall policy",
    "show vpn ipsec phase1-interface",
    "show vpn ipsec phase2-interface",
    "show system snmp community",
    "show system ntp",
    "show log syslogd setting",
]

# (remote path, local file, regex of lines to drop)
LINUX_FILES = [
    ("/etc/kea/kea-dhcp4.conf", "kea-dhcp4.conf", r"^\s*(#|//|/\*|\*|$)"),
    ("/etc/chrony/chrony.conf", "chrony.conf", r"^\s*([#;!%]|$)"),
    ("/etc/rsyslog.d/10-remote.conf", "rsyslog-remote.conf", r"^\s*(#|$)"),
    ("/etc/zabbix/zabbix_proxy.conf", "zabbix_proxy.conf", r"^\s*(#|$)"),
]

SYSLOG_LINE = re.compile(r"^\*?[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}(\.\d+)?:\s*%")


CREDENTIALS_FILE = ROOT / "scripts" / "credentials.local"  # git-ignored, never printed


def load_credentials() -> dict[str, str]:
    """Read KEY=VALUE lines from scripts/credentials.local, if it exists."""
    if not CREDENTIALS_FILE.exists():
        return {}
    values = {}
    for line in CREDENTIALS_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


CREDENTIALS = load_credentials()
NO_PROMPT = False  # set by --no-prompt: fail instead of waiting for input


def ask(env: str, prompt: str, secret: bool = True, optional: bool = False) -> str:
    value = os.environ.get(env)
    if value is not None:
        return value
    value = CREDENTIALS.get(env)
    if value or (optional and value is not None):
        return value
    if NO_PROMPT or not sys.stdin.isatty():
        raise SystemExit(f"{env} is not set: fill it in {CREDENTIALS_FILE.name} or run in a terminal")
    suffix = " (Enter if none)" if optional else ""
    reader = getpass.getpass if secret else input
    try:
        return reader(f"{prompt}{suffix}: ")
    except EOFError:
        raise SystemExit(f"{env} is not set: fill it in {CREDENTIALS_FILE.name} or run in a terminal")


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- EVE-NG API


class Eve:
    def __init__(self, host: str, user: str, password: str):
        self.base = f"http://{host}/api"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        body = json.dumps({"username": user, "password": password, "html5": "-1"}).encode()
        req = urllib.request.Request(
            f"{self.base}/auth/login", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        self.opener.open(req, timeout=15)

    def get(self, path: str) -> dict:
        url = self.base + urllib.parse.quote(path, safe="/")
        with self.opener.open(url, timeout=15) as resp:
            return json.load(resp)

    def labs(self, folder: str = "/", depth: int = 0) -> list[str]:
        data = self.get(f"/folders{folder}").get("data", {})
        found = [lab.get("path") or f"{folder.rstrip('/')}/{lab['file']}" for lab in data.get("labs", [])]
        if depth < 3:
            for sub in data.get("folders", []):
                if sub.get("name") == "..":
                    continue
                found += self.labs(sub["path"], depth + 1)
        return found

    def nodes(self, lab: str) -> dict[str, dict]:
        self.get(f"/labs{lab}")  # EVE-NG 6 answers 404 on /nodes until the lab is loaded
        data = self.get(f"/labs{lab}/nodes").get("data", {})
        return {n["name"]: n for n in data.values()}


def console_of(node: dict) -> tuple[str, int] | None:
    url = urllib.parse.urlparse(node.get("url", ""))
    if url.scheme != "telnet" or not url.port:
        return None
    return url.hostname, url.port


# --------------------------------------------------------------------------- output files


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")
    log(f"  saved {path.relative_to(ROOT)} ({text.count(chr(10)) + 1} lines)")


def clean_cisco(raw: str) -> tuple[str, int]:
    lines = raw.replace("\r", "").split("\n")
    start = 0
    for i, line in enumerate(lines):
        if line.startswith("Current configuration"):
            start = i + 1
            break
    lines = lines[start:]
    kept, dropped, in_banner = [], 0, False
    for line in lines:
        if line.startswith("Building configuration"):
            continue
        if SYSLOG_LINE.match(line):
            dropped += 1
            continue
        # IOS never prints blank lines outside banners; the vIOS-L2 console adds some
        if not line.strip() and not in_banner:
            continue
        if line.startswith("banner ") and line.count("^C") == 1:
            in_banner = True
        elif in_banner and "^C" in line:
            in_banner = False
        kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
    if kept and kept[-1].strip() != "end":
        while kept and kept[-1].strip() != "end":
            kept.pop()
    return "\n".join(kept), dropped


# --------------------------------------------------------------------------- Cisco


def collect_cisco(name: str, host: str, port: int, creds: dict) -> None:
    from netmiko import ConnectHandler

    conn = ConnectHandler(
        device_type="cisco_ios_telnet", host=host, port=port,
        username=creds["cisco_user"], password=creds["cisco_pass"], secret=creds["cisco_enable"],
        conn_timeout=20, fast_cli=False,
    )
    try:
        if not conn.check_enable_mode():
            conn.enable()
        raw = conn.send_command("show running-config", read_timeout=120)
    finally:
        conn.disconnect()
    text, dropped = clean_cisco(raw)
    if "hostname" not in text:
        raise RuntimeError("output does not look like a running-config")
    write(ROOT / "configs" / "cisco" / f"{name.lower()}.txt", text)
    if dropped:
        log(f"  note: removed {dropped} console log line(s) from the output; review the file")


# --------------------------------------------------------------------------- shared console helper


class Console:
    """Raw console session (FortiGate, Linux) on top of netmiko's terminal-server driver."""

    def __init__(self, host: str, port: int):
        from netmiko import ConnectHandler

        self.conn = ConnectHandler(
            device_type="generic_termserver_telnet", host=host, port=port,
            username="", password="", conn_timeout=20, fast_cli=False,
        )

    def read_for(self, seconds: float) -> str:
        out, end = "", time.time() + seconds
        while time.time() < end:
            out += self.conn.read_channel()
            time.sleep(0.2)
        return out.replace("\r", "")

    def send(self, text: str) -> None:
        self.conn.write_channel(text + "\n")

    def until(self, pattern: str, timeout: float = 60) -> str:
        return self.conn.read_until_pattern(pattern=pattern, read_timeout=timeout).replace("\r", "")

    def login(self, user: str, password: str, prompt: str) -> str:
        buf = ""
        self.send("")
        for _ in range(15):
            buf += self.read_for(2)
            tail = buf.rstrip("\n").split("\n")[-1]
            if re.search(prompt, tail):
                return tail
            if re.search(r"login:\s*$", tail, re.I):
                self.send(user)
                buf = ""
            elif re.search(r"password:\s*$", tail, re.I):
                self.send(password)
                buf = ""
            elif "--More--" in tail:
                self.conn.write_channel("q")
                buf = ""
            else:
                self.send("")
        raise RuntimeError("could not reach a shell prompt on the console (check credentials)")

    def close(self) -> None:
        self.conn.disconnect()


# --------------------------------------------------------------------------- FortiGate


def collect_fortigate(name: str, host: str, port: int, creds: dict) -> None:
    con = Console(host, port)
    try:
        tail = con.login(creds["fgt_user"], creds["fgt_pass"], r"\S+ (\([^)]*\) )?[#$] ?$")
        m = re.search(r"(\S+) (\([^)]*\) )?[#$] ?$", tail)
        if m.group(2):
            raise RuntimeError(
                f"console is inside a config section ({m.group(2).strip()}); "
                "leave it manually with 'abort' or 'end' and run again"
            )
        # non-capturing groups only: netmiko splits the output with this pattern
        prompt = re.escape(m.group(1)) + r" (?:\([^)]*\) )?[#$] ?$"

        for cmd in ("config system console", "set output standard", "end"):
            con.send(cmd)
            con.until(prompt, 20)
        log("  console paging set to standard (authorized change)")

        sections = []
        for cmd in FGT_SHOW:
            con.send(cmd)
            out = con.until(prompt, 90)
            lines = out.split("\n")
            if lines and cmd in lines[0]:
                lines = lines[1:]
            if lines and re.search(prompt, lines[-1]):
                lines = lines[:-1]
            sections.append("\n".join(lines).strip())
        con.send("exit")
    finally:
        con.close()
    write(ROOT / "configs" / "fortigate" / f"{name.lower()}.txt", "\n\n".join(s for s in sections if s))


# --------------------------------------------------------------------------- Linux


def collect_linux(host: str, port: int, creds: dict) -> None:
    con = Console(host, port)
    marker = "CCPROMPT> "
    prompt = re.escape(marker) + r"$"
    try:
        con.login(creds["linux_user"], creds["linux_pass"], r"[$#] ?$")
        con.send(f"export TERM=dumb PS1='{marker}'; stty cols 400 -echo")
        con.until(prompt, 20)

        con.send("sudo -k; sudo -p 'CCSUDO:' true")
        out = con.until(r"(?:CCSUDO:|" + prompt + ")", 20)
        if "CCSUDO:" in out:
            con.send(creds["linux_pass"])
            out = con.until(prompt, 20)
        if "incorrect" in out.lower() or "not in the sudoers" in out.lower():
            raise RuntimeError("sudo failed")

        def run(cmd: str) -> tuple[str, int]:
            con.send(f"{cmd}; echo __RC=$?")
            out = con.until(r"__RC=\d+\r?\n" + prompt, 60)
            body, rc = re.search(r"(.*)__RC=(\d+)\n", out, re.S).groups()
            return body.strip("\n"), int(rc)

        listing, _ = run("ls -1 /etc/netplan/*.yaml")
        netplan = [p for p in listing.split("\n") if p.endswith(".yaml")]
        for i, path in enumerate(netplan):
            body, rc = run(f"sudo -n grep -vE '^\\s*(#|$)' {path}")
            local = "netplan.yaml" if len(netplan) == 1 else f"netplan-{Path(path).name}"
            if rc == 0:
                write(ROOT / "linux" / local, body)

        for remote, local, drop in LINUX_FILES:
            body, rc = run(f"sudo -n grep -vE '{drop}' {remote}")
            if rc == 0:
                write(ROOT / "linux" / local, body)
            else:
                folder = remote.rsplit("/", 1)[0]
                names, _ = run(f"ls -1 {folder}")
                log(f"  MISSING {remote}. Files in {folder}: {', '.join(names.split())}")
        con.send("exit")
    finally:
        con.close()


# --------------------------------------------------------------------------- Grafana


def collect_grafana(url: str, user: str, password: str, uid: str | None) -> None:
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()

    def get(path: str):
        req = urllib.request.Request(url.rstrip("/") + path, headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)

    if not uid:
        hits = [h for h in get("/api/search?query=NOC") if h.get("type") == "dash-db"]
        if len(hits) != 1:
            names = ", ".join(f"{h['title']} (uid {h['uid']})" for h in hits) or "none"
            raise RuntimeError(f"expected one NOC dashboard, found: {names}. Use --grafana-uid")
        uid = hits[0]["uid"]
    dashboard = get(f"/api/dashboards/uid/{uid}")["dashboard"]
    renamed, removed = translate_dashboard(dashboard)
    write(ROOT / "grafana" / "noc-dashboard.json", json.dumps(dashboard, indent=2, ensure_ascii=False))
    log(f"  dashboard and {renamed} panel title(s) translated, {removed} credential field(s) removed "
        "(live dashboard unchanged)")


# The live dashboard keeps its titles; only the exported copy is translated.
DASHBOARD_TITLE = "NOC — Corporate Network Lab"
PANEL_TITLES = {
    "TUNNEL INTERFACE": "WAN & VPN traffic — FGT-HQ",
    "ACTIVE PROBLEMS": "Active problems",
    "SNMP availability": "Device availability",
    "CPU (%) — roteadores e firewalls": "CPU (%) — routers & firewalls",
    "Memória (%) — roteadores e firewalls": "Memory (%) — routers & firewalls",
}
CREDENTIAL_KEYS = {"password", "basicauthpassword", "securejsondata", "token", "apikey", "api_key"}


def translate_dashboard(dashboard: dict) -> tuple[int, int]:
    renamed = removed = 0

    def walk(node):
        nonlocal renamed, removed
        if isinstance(node, dict):
            for key in [k for k in node if k.lower() in CREDENTIAL_KEYS]:
                del node[key]
                removed += 1
            if node.get("text") == "UNKNWON":  # typo in the live value mapping
                node["text"] = "UNKNOWN"
            if node.get("title") in PANEL_TITLES:
                node["title"] = PANEL_TITLES[node["title"]]
                renamed += 1
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(dashboard)
    dashboard["title"] = DASHBOARD_TITLE
    missing = len(PANEL_TITLES) - renamed
    if missing > 0:
        log(f"  note: {missing} expected panel title(s) were not found; review the JSON")
    return renamed, removed


# --------------------------------------------------------------------------- sanitize


def find_bash() -> str | None:
    for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
        if Path(candidate).exists():
            return candidate
    found = shutil.which("bash")
    if found and "system32" in found.lower():
        return None  # WSL launcher: different paths, do not use implicitly
    return found


def sanitize() -> bool:
    bash = find_bash()
    if not bash:
        log("Git Bash not found: run 'bash scripts/sanitize.sh configs' and 'bash scripts/sanitize.sh linux' yourself")
        return False
    if not (ROOT / "scripts" / "secrets.local").exists():
        log("WARNING: scripts/secrets.local not found; only the generic patterns will be applied")
    ok = True
    for folder in ("configs", "linux", "grafana"):
        result = subprocess.run([bash, "scripts/sanitize.sh", folder], cwd=ROOT, capture_output=True, text=True)
        last = (result.stdout.strip().split("\n") or [""])[-1]
        log(f"  sanitize {folder}: {last}")
        ok &= result.returncode == 0
    return ok


# --------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--eve", required=True, help="EVE-NG IP or hostname")
    ap.add_argument("--lab", help='lab path as shown by --list, e.g. "/Folder/lab.unl"')
    ap.add_argument("--list", action="store_true", help="list labs (or the lab's nodes with --lab) and exit")
    ap.add_argument("--only", default="cisco,fortigate,linux,grafana",
                    help="comma list: cisco, fortigate, linux, grafana (default: all)")
    ap.add_argument("--nodes", help="comma list of node names to collect (default: all of each type)")
    ap.add_argument("--grafana-uid", help="dashboard uid, if the search finds more than one")
    ap.add_argument("--no-sanitize", action="store_true", help="skip scripts/sanitize.sh (not recommended)")
    ap.add_argument("--no-prompt", action="store_true",
                    help="never ask interactively; take credentials only from env / credentials.local")
    args = ap.parse_args()
    global NO_PROMPT
    NO_PROMPT = args.no_prompt

    parts = {p.strip() for p in args.only.split(",") if p.strip()}
    wanted = {n.strip().lower() for n in args.nodes.split(",")} if args.nodes else None

    eve = Eve(args.eve, ask("EVE_USER", "EVE-NG user", secret=False), ask("EVE_PASS", "EVE-NG password"))

    if args.list and not args.lab:
        for lab in eve.labs():
            log(lab)
        return 0
    if not args.lab:
        ap.error("--lab is required (run with --list to see the lab paths)")
    if not args.lab.startswith("/"):
        args.lab = "/" + args.lab

    nodes = eve.nodes(args.lab)
    if args.list:
        states = {0: "stopped", 1: "starting", 2: "running", 3: "running"}
        for name, node in sorted(nodes.items()):
            state = states.get(node.get("status"), f"status={node.get('status')}")
            log(f"{name:10} {node.get('template', ''):12} {state:9} {node.get('url', '')}")
        targets = CISCO_NODES + FORTIGATE_NODES + [LINUX_NODE]
        ready = [n for n in targets if n.lower() in {k.lower() for k in nodes}
                 and console_of({k.lower(): v for k, v in nodes.items()}[n.lower()])]
        log(f"\n{len(nodes)} nodes; {len(ready)} of {len(targets)} collection targets have a telnet console")
        return 0

    creds: dict[str, str] = {}
    if "cisco" in parts:
        creds["cisco_user"] = ask("CISCO_USER", "Cisco console user", secret=False, optional=True)
        creds["cisco_pass"] = ask("CISCO_PASS", "Cisco console password", optional=True)
        creds["cisco_enable"] = ask("CISCO_ENABLE", "Cisco enable secret", optional=True)
    if "fortigate" in parts:
        creds["fgt_user"] = ask("FGT_USER", "FortiGate user", secret=False)
        creds["fgt_pass"] = ask("FGT_PASS", "FortiGate password")
    if "linux" in parts:
        creds["linux_user"] = ask("LINUX_USER", "Linux user", secret=False)
        creds["linux_pass"] = ask("LINUX_PASS", "Linux password (also used for sudo)")

    jobs = []
    if "cisco" in parts:
        jobs += [(n, collect_cisco) for n in CISCO_NODES]
    if "fortigate" in parts:
        jobs += [(n, collect_fortigate) for n in FORTIGATE_NODES]
    if "linux" in parts:
        jobs.append((LINUX_NODE, lambda _n, h, p, c: collect_linux(h, p, c)))

    failures = []
    by_lower = {k.lower(): v for k, v in nodes.items()}
    for name, func in jobs:
        if wanted and name.lower() not in wanted:
            continue
        log(f"{name}:")
        node = by_lower.get(name.lower())
        target = console_of(node) if node else None
        if not target:
            reason = "not found in the lab" if not node else f"console is not telnet ({node.get('url', '')})"
            log(f"  SKIPPED: {reason}")
            failures.append(name)
            continue
        try:
            func(name, target[0], target[1], creds)
        except Exception as exc:  # keep going with the other devices
            log(f"  FAILED: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}")
            failures.append(name)

    if "grafana" in parts:
        log("Grafana:")
        try:
            collect_grafana(
                os.environ.get("GRAFANA_URL", "http://192.168.154.30:3000"),
                ask("GRAFANA_USER", "Grafana user", secret=False),
                ask("GRAFANA_PASS", "Grafana password"),
                args.grafana_uid,
            )
        except Exception as exc:
            log(f"  FAILED: {type(exc).__name__}: {exc}")
            failures.append("Grafana")

    sanitized = True
    if not args.no_sanitize:
        log("Sanitize:")
        sanitized = sanitize()

    log("")
    log("Done." if not failures and sanitized else f"Finished with problems: {', '.join(failures) or 'sanitize'}")
    return 0 if not failures and sanitized else 1


if __name__ == "__main__":
    sys.exit(main())
