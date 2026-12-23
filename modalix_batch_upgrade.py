#!/usr/bin/env python3
"""
ModaFleet - SiMa Modalix Platform Manager (batch upgrader / process manager): 2.1.x  ->  3.0.1  (eLxr)

Follows the SiMa.ai tech note "Convert 2.1.3 to 3.0.0":
  https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0

A full-screen manager that runs until Ctrl+C:
  * continuously ARP-scans the subnet (default 10.42.0.0/24) for boards,
  * logs into each new board (sima / edgeai) and reads /etc/buildinfo,
  * queues every Modalix that is not on 3.x and converts it with NetBoot + autoflash,
  * verifies the board rebooted into 3.x and shows COMPLETE - UNPLUG NOW,
  * reports boards being plugged in and UNPLUGGED.

Every flash runs as its own process in its own pseudo-terminal. From the dashboard you
can step into any process to watch its live output (and answer prompts), then Esc back.

Flash engines
  shared (default, --parallel N, N>=1)
      One TFTP server process (UDP 69) built from sima-cli's own netboot code serves every
      board; one flash process per board does what `sima-cli bootimg --netboot --devkit IP
      --autoflash` does (U-Boot netboot setup -> wait for NetBoot -> dd image to eMMC -> reboot).
  stock (--engine stock)
      Runs `sima-cli bootimg -v 3.0.1 --netboot --devkit IP --autoflash --yes` per board,
      strictly one at a time (each run owns UDP 69).

Keys
  Dashboard : Up/Down select board | Enter open its process | s TFTP server | e event log
              Tab cycle processes  | r restart TFTP server   | Ctrl+C quit
  Process   : Esc back | PgUp/PgDn/Home/End scroll | Tab next process
              (other typed keys + Enter are sent to the process, e.g. to answer a prompt)

Requirements: python3, nmap, sshpass, sima-cli >= 2.1.19, sudo rights.
"""

import argparse
import codecs
import collections
import glob
import csv
import curses
import datetime as dt
import fcntl
import ipaddress
import json
import os
import pty
import pwd
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

SCRIPT = os.path.abspath(__file__)
SCRIPT_DIR = os.path.dirname(SCRIPT)

# =========================================================================== helpers


def parse_version(text):
    """Return ((major, minor, patch), raw_string) parsed from /etc/buildinfo."""
    for key in ("SIMA_BUILD_VERSION", "DISTRO_VERSION"):
        m = re.search(rf"^\s*{key}\s*=\s*(\S+)", text, re.M)
        if m:
            v = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", m.group(1))
            if v:
                return (int(v.group(1)), int(v.group(2)), int(v.group(3) or 0)), m.group(1)
    v = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", text)
    if v:
        return tuple(int(x) for x in v.groups()), v.group(0)
    return None, None


def vstr(t):
    return ".".join(map(str, t))


# ---- Title Case for everything the script displays ------------------------------------------
_MINOR = {"a", "an", "the", "and", "but", "or", "nor", "for", "on", "at", "to", "by", "of", "in",
          "as", "via", "per", "vs"}
_ACRONYMS = {w.upper(): w for w in ("SSH", "TFTP", "MAC", "IP", "IPs", "UDP", "OK", "PID", "CLI", "NEAT",
                                    "DHCP", "USB", "URL", "API", "PCIe", "SoM", "MB", "GB", "UI", "ID")}
_KEEP = {"sima-cli", "eMMC", "NetBoot", "U-Boot", "SiMa", "tRoot", "Modalix", "x"}
_QUOTED = re.compile(r"(?<![A-Za-z])('[^']*'|\"[^\"]*\")(?![A-Za-z])")


def _tc_word(core, first):
    if not core or core in _KEEP:
        return core
    if any(ch.isdigit() for ch in core) or any(c in core for c in "/_.=@:\\$%{}<>|") or core.startswith("-"):
        return core                                 # IPs, MACs, versions, paths, flags
    if core.upper() in _ACRONYMS:
        return _ACRONYMS[core.upper()]
    if "-" in core:
        return "-".join(_tc_word(p, i == 0) for i, p in enumerate(core.split("-")))
    low = core.lower()
    if not first and low in _MINOR:
        return low
    if core.isupper() or core == low:              # SHOUTING or lower -> Title
        return low[0].upper() + low[1:]
    return core                                     # mixed case (NetBoot, eMMC, ...) stays


def title_case(text):
    """Title Case a UI string while keeping IPs, MACs, versions, paths, quotes and acronyms intact."""
    out = []
    parts = _QUOTED.split(str(text))
    for pi, part in enumerate(parts):
        final_part = not any(p.strip() for p in parts[pi + 1:])
        if _QUOTED.fullmatch(part or "~"):
            out.append(part)
            continue
        first = not out or out[-1].rstrip().endswith((":", ".", "!", "?", "-", "|", "(", "->"))
        toks = re.split(r"(\s+)", part)
        words, prev_core = [], ""
        for i, tok in enumerate(toks):
            if not tok or tok.isspace():
                words.append(tok)
                continue
            m = re.match(r"^([(\[{'\"]*)(.*?)([)\]}.,;:!?'\"]*)$", tok)
            lead, core, trail = m.groups()
            nxt = next((t for t in toks[i + 1:] if t and not t.isspace()), None)
            # a minor word that ends a phrase is capitalised ("Plugged In - ...")
            last = (nxt is None and final_part) or nxt in ("-", "->", "|") or bool(trail and trail[-1] in ".:!?,;)")
            if len(core) == 1 and core.isalpha() and (prev_core[:1].isdigit() or (lead == "(" and trail == ")")):
                words.append(tok)                       # units: "30 s", "5 s"
            else:
                words.append(lead + _tc_word(core, first or bool(lead) or last) + trail)
            first = bool(trail and trail[-1] in ".:!?") or core in ("-", "->", "|", "=>")
            prev_core = core
        out.append("".join(words))
    return "".join(out)


def port_open(ip, port=22, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def local_ips():
    ips = set()
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr"], capture_output=True, text=True).stdout
        ips.update(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out))
    except FileNotFoundError:
        pass
    return ips


def arp_scan(subnet):
    """Return ({ip: mac_or_None}, error) for hosts answering an ARP ping (needs root)."""
    cmd = ["nmap", "-n", "-sn", "-PR", "-T4", "--max-retries", "2", "-oX", "-", subnet]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {}, "nmap scan timed out"
    if res.returncode != 0:
        return {}, f"nmap failed: {res.stderr.strip()[:200]}"
    hosts = {}
    try:
        root = ET.fromstring(res.stdout)
    except ET.ParseError:
        return {}, "nmap output unreadable"
    for h in root.findall("host"):
        st = h.find("status")
        if st is None or st.get("state") != "up":
            continue
        ip = mac = None
        for a in h.findall("address"):
            if a.get("addrtype") == "ipv4":
                ip = a.get("addr")
            elif a.get("addrtype") == "mac":
                mac = a.get("addr").lower()
        if ip:
            hosts[ip] = mac
    return hosts, None


SSH_REMOTE_CMD = (
    "echo '@@BUILDINFO'; cat /etc/buildinfo 2>/dev/null; "
    "echo '@@MODEL'; tr -d '\\0' < /proc/device-tree/model 2>/dev/null; echo; "
    "echo '@@CMDLINE'; cat /proc/cmdline 2>/dev/null; "
    "echo '@@LINK'; for i in /sys/class/net/*; do n=${i##*/}; [ \"$(cat $i/operstate 2>/dev/null)\" = up ] "
    "&& echo \"$n $(cat $i/speed 2>/dev/null) $(cat $i/duplex 2>/dev/null)\"; done; "
    "echo '@@UPTIME'; cut -d' ' -f1 /proc/uptime; echo '@@END'"
)


def ssh_shell_cmd(ip, user, escape="none"):
    """Interactive login; the password is passed in the SSHPASS environment variable, never on the command line."""
    return ["sshpass", "-e", "ssh", "-F", "/dev/null", "-tt", "-e", escape,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",      # reflashing changes the host key
            "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",                # notice an unplugged card
            "-o", "PreferredAuthentications=password,keyboard-interactive",
            "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1", "-l", user, ip]


def ssh_probe(ip, user, password, timeout=15):
    """SSH into the device; returns dict(ok, error, auth, buildinfo, model, cmdline, uptime, netboot)."""
    cmd = [
        "sshpass", "-p", password, "ssh",
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR", "-o", f"ConnectTimeout={min(timeout, 10)}",
        "-o", "PreferredAuthentications=password,keyboard-interactive",
        "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1",
        f"{user}@{ip}", SSH_REMOTE_CMD,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10,
                             stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ssh timeout"}
    if res.returncode == 5 or "Permission denied" in res.stderr:
        return {"ok": False, "error": "login refused (wrong user/password)", "auth": True}
    if "@@END" not in res.stdout:
        return {"ok": False, "error": (res.stderr.strip() or f"ssh rc={res.returncode}")[:200]}
    sections, cur = {}, None
    for line in res.stdout.splitlines():
        if line.startswith("@@"):
            cur = line[2:]
            sections[cur] = []
        elif cur:
            sections[cur].append(line)
    get = lambda k: "\n".join(sections.get(k, [])).strip()  # noqa: E731
    try:
        uptime = float(get("UPTIME") or "nan")
    except ValueError:
        uptime = float("nan")
    cmdline = get("CMDLINE")
    link = None                                  # (iface, Mb/s, duplex) of the first wired link that is up
    for line in get("LINK").splitlines():
        f = line.split()
        if len(f) >= 2 and f[1].lstrip("-").isdigit() and int(f[1]) > 0 and f[0] != "lo":
            link = (f[0], int(f[1]), f[2] if len(f) > 2 else "")
            break
    return {
        "link": link,
        "ok": True, "buildinfo": get("BUILDINFO"), "model": get("MODEL"),
        "cmdline": cmdline, "uptime": uptime,
        # sima-cli's own readiness check uses this to recognise the NetBoot ramdisk system.
        "netboot": "root=/dev/ram0" in cmdline.split(),
    }


# =========================================================================== device filter

SIMA_MAC_PREFIX = "68:e1:54"              # IEEE OUI of SiMa.ai: every Modalix NIC so far


def mac_allowed(mac, prefixes):
    if not mac or prefixes == "any":      # no MAC (rare): can not tell, check it over SSH
        return True
    return any(mac.lower().startswith(p) for p in prefixes.split(","))


_OUI = None


def mac_vendor(mac):
    """Vendor name from the system's IEEE list (ieee-data), '' if unknown."""
    global _OUI
    if _OUI is None:
        _OUI = {}
        try:
            with open("/usr/share/ieee-data/oui.txt", errors="replace") as f:
                for line in f:
                    if "(hex)" in line:
                        a, _, name = line.partition("(hex)")
                        _OUI[a.strip().replace("-", ":").lower()] = name.strip()
        except OSError:
            pass
    return _OUI.get((mac or "")[:8].lower(), "")


# =========================================================================== settings

SETTINGS_FILE = os.path.join(SCRIPT_DIR, "settings.json")
# key, label, type, min, max, help
SETTINGS = [
    ("parallel", "Parallel Flashes", "int", 1, 16, "Max Boards Flashed at Once (Shared Engine)"),
    ("interval", "Scan Interval (s)", "float", 0.5, 60, "How Often the Subnet Is Scanned"),
    ("missing_scans", "Missed Scans Before Unplugged", "int", 1, 20, "Consecutive Scans a Board May Miss"),
    ("retries", "Automatic Retries", "int", 0, 10, "How Often a Failed Board Is Retried Before It Is Marked Failed"),
    ("missing_timeout", "Reboot Grace (s)", "int", 30, 3600,
     "How Long a Flashing / Verifying Board May Be Off the Network"),
    ("done_evict", "Auto-Clear After Complete (s)", "int", 0, 86400, "0 = Never"),
    ("keep_unplugged", "Keep Unplugged Rows (s)", "int", 0, 3600, "How Long Greyed-Out Rows Stay"),
    ("verify_timeout", "Verify Timeout (s)", "int", 60, 7200, "Wait for the Board to Boot the New Firmware"),
    ("netboot_timeout", "NetBoot Timeout (s)", "int", 60, 7200, "Wait for a Board to Come Up in NetBoot"),
    ("stall_timeout", "Stalled Flash Timeout (s)", "int", 0, 3600,
     "Stop and Retry a Flash Whose Progress Has Not Moved This Long (0 = Never)"),
    ("min_version", "Minimum Source Version", "version", None, None, "Boards Below This Need 'sima-cli update'"),
    ("allow_older", "Allow Older Boards", "bool", None, None, "Also Flash Boards Below the Minimum Version"),
    ("mac_prefixes", "Modalix MAC Prefixes", "macs", None, None,
     "Only Devices With These MAC Prefixes Are Checked (Comma-Separated; 'any' = Every Device)"),
    ("user", "SSH User", "str", None, None, "Login for Every Board"),
    ("password", "SSH Password", "password", None, None, "Not Saved to Disk"),
]
SETTINGS_BY_KEY = {k[0]: k for k in SETTINGS}


def parse_setting(key, raw):
    """Validate a setting value (from the UI) and return it typed. Raises ValueError with a message."""
    _, label, typ, lo, hi, _ = SETTINGS_BY_KEY[key]
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        if str(raw).strip().lower() in ("1", "true", "yes", "on"):
            return True
        if str(raw).strip().lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{label}: Enter Yes or No")
    if typ in ("int", "float"):
        try:
            v = int(raw) if typ == "int" else float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{label}: Enter a Number") from None
        if v < lo or v > hi:
            raise ValueError(f"{label}: Must Be Between {lo:g} and {hi:g}")
        return v
    if typ == "version":
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(raw).strip()):
            raise ValueError(f"{label}: Use the Form 2.1.3")
        return str(raw).strip()
    if typ == "macs":
        v = str(raw).strip().lower()
        if v in ("any", "all", "*"):
            return "any"
        parts = [p.strip().replace("-", ":") for p in v.split(",") if p.strip()]
        if not parts or not all(re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){0,5}", p) for p in parts):
            raise ValueError(f"{label}: Use the Form 68:e1:54, Comma-Separated, or 'any'")
        return ",".join(parts)
    v = str(raw)
    if not v.strip():
        raise ValueError(f"{label}: Cannot Be Empty")
    return v if typ == "password" else v.strip()


def load_saved_settings():
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for k, v in data.items():
        if k in SETTINGS_BY_KEY and k != "password":
            try:
                out[k] = parse_setting(k, v)
            except ValueError:
                pass
    return out


def save_settings(changes):
    """Merge the changed settings into settings.json (never the password)."""
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.update({k: v for k, v in changes.items() if k != "password"})
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, SETTINGS_FILE)
    if os.environ.get("SUDO_UID"):
        try:
            os.chown(SETTINGS_FILE, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        except (OSError, KeyError, ValueError):
            pass


# =========================================================================== network monitor

SS_ADDR = re.compile(r"(\d+\.\d+\.\d+\.\d+):(\d+)\s+(\d+\.\d+\.\d+\.\d+):(\d+)")


def fmt_rate(bps):
    """bits/s -> '534 Mb/s' / '1.2 Gb/s'."""
    mbps = bps / 1e6
    if mbps >= 1000:
        return f"{mbps / 1000:.2f} Gb/s"
    return f"{mbps:.0f} Mb/s" if mbps >= 10 else f"{mbps:.1f} Mb/s"


class NetMonitor:
    """
    Measures how much of the link the upgrade uses, once a second:
      * host interface on the board subnet: link speed, TX/RX bits/s (from /sys/class/net/*/statistics)
      * per board: bits/s of the host's TCP connections to it (the SSH/SFTP image copy), from `ss -ti`
    """

    def __init__(self, subnet):
        self.net = ipaddress.ip_network(subnet, strict=False)
        self.iface = self._find_iface()
        self.speed = self._read(f"/sys/class/net/{self.iface}/speed") if self.iface else None
        self.duplex = self._read(f"/sys/class/net/{self.iface}/duplex", str) if self.iface else None
        self.tx_bps = self.rx_bps = self.peak_bps = 0.0
        self.history = collections.deque(maxlen=120)      # TX Mb/s, one sample per second
        self.peers = {}                                   # ip -> {"tx_bps", "rx_bps"}
        self._conns = {}
        self._prev = None
        self.samples = 0

    def _find_iface(self):
        out = subprocess.run(["ip", "-o", "-4", "addr"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if m and ipaddress.ip_address(m.group(2)) in self.net:
                return m.group(1)
        return None

    @staticmethod
    def _read(path, cast=int):
        try:
            with open(path) as f:
                v = cast(f.read().strip())
            return v if cast is not int or v > 0 else None
        except (OSError, ValueError):
            return None

    def sample(self):
        now = time.monotonic()
        tx = self._read(f"/sys/class/net/{self.iface}/statistics/tx_bytes") if self.iface else None
        rx = self._read(f"/sys/class/net/{self.iface}/statistics/rx_bytes") if self.iface else None
        if self.iface:
            self.speed = self._read(f"/sys/class/net/{self.iface}/speed") or self.speed
        conns = self._ss()
        if self._prev is not None:
            t0, tx0, rx0 = self._prev
            dt = max(now - t0, 1e-3)
            if tx is not None and tx0 is not None:
                self.tx_bps = max(0, tx - tx0) * 8 / dt
                self.rx_bps = max(0, (rx or 0) - (rx0 or 0)) * 8 / dt
            peers = collections.defaultdict(lambda: {"tx_bps": 0.0, "rx_bps": 0.0})
            for key, (ip, acked, recv) in conns.items():
                old = self._conns.get(key)
                d_tx = acked - old[1] if old else (acked if self.samples > 1 else 0)
                d_rx = recv - old[2] if old else (recv if self.samples > 1 else 0)
                peers[ip]["tx_bps"] += max(0, d_tx) * 8 / dt
                peers[ip]["rx_bps"] += max(0, d_rx) * 8 / dt
            self.peers = dict(peers)
            self.peak_bps = max(self.peak_bps, self.tx_bps)
            self.history.append(round(self.tx_bps / 1e6, 1))
        self._conns = conns
        self._prev = (now, tx, rx)
        self.samples += 1

    def _ss(self):
        try:
            out = subprocess.run(["ss", "-tinH", "state", "established", f"( dst {self.net} )"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
        conns, key = {}, None
        for line in out.splitlines():
            m = SS_ADDR.search(line)
            if m:
                key = (m.group(1), m.group(2), m.group(3), m.group(4))
                continue
            if key:
                acked = re.search(r"bytes_acked:(\d+)", line)
                recv = re.search(r"bytes_received:(\d+)", line)
                conns[key] = (key[2], int(acked.group(1)) if acked else 0, int(recv.group(1)) if recv else 0)
                key = None
        return conns

    def util(self):
        return self.tx_bps / (self.speed * 1e6) if self.speed else 0.0

    def info(self):
        return {"iface": self.iface, "speed": self.speed, "duplex": self.duplex,
                "tx_bps": self.tx_bps, "rx_bps": self.rx_bps, "peak_bps": self.peak_bps,
                "util": self.util(), "history": list(self.history)}


# =========================================================================== flash progress

RAW_CACHE = os.path.join(SCRIPT_DIR, ".cache", "image-sizes.json")


def give_to_user(*paths):
    """Running under sudo: hand files we create back to the real user."""
    if not os.environ.get("SUDO_UID"):
        return
    for pth in paths:
        try:
            os.chown(pth, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        except (OSError, KeyError, ValueError):
            pass


class ImageSizer:
    """Uncompressed size of an eMMC .img.gz (needed to turn dd's 'bytes copied' into a %).
    Measured once in the background by streaming through gzip, then cached on disk."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sizes, self.busy = {}, set()
        try:
            with open(RAW_CACHE) as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}

    @staticmethod
    def _key(path):
        st = os.stat(path)
        return f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}"

    def get(self, path):
        """Uncompressed bytes, or None while it is still being measured."""
        if not path or not path.endswith(".gz") or not os.path.isfile(path):
            return None
        try:
            key = self._key(path)
        except OSError:
            return None
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            if key not in self.busy:
                self.busy.add(key)
                threading.Thread(target=self._measure, args=(path, key), daemon=True).start()
        return None

    def _measure(self, path, key):
        import gzip
        total = 0
        try:
            with gzip.open(path, "rb") as f:
                while True:
                    chunk = f.read(16 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
        except OSError:
            total = None
        with self.lock:
            self.busy.discard(key)
            if total:
                self.cache[key] = total
                try:
                    os.makedirs(os.path.dirname(RAW_CACHE), exist_ok=True)
                    with open(RAW_CACHE, "w") as fh:
                        json.dump(self.cache, fh, indent=1)
                    give_to_user(os.path.dirname(RAW_CACHE), RAW_CACHE)
                except OSError:
                    pass


RETRY_DELAY_S = 15           # pause before an automatic retry

HISTORY_FILE = os.path.join(SCRIPT_DIR, "completed.csv")
HISTORY_COLS = ["completed_at", "ip", "mac", "from_version", "to_version", "started_at", "minutes", "attempts", "note"]
RE_EVENT = re.compile(r"\[([\dT:-]+)\] \S+\s+(\d+\.\d+\.\d+\.\d+) \(([0-9a-f:]{17})\): (.*)")


class History:
    """Every completed board, kept across restarts in completed.csv."""

    def __init__(self, logs_root=None):
        self.lock = threading.Lock()
        self.rows, self.error = [], None
        try:
            with open(HISTORY_FILE, newline="") as f:
                self.rows = [{c: r.get(c) or "" for c in HISTORY_COLS} for r in csv.DictReader(f)
                             if r.get("completed_at")]
        except OSError:
            pass
        if logs_root:
            self._import_logs(logs_root)

    def _import_logs(self, root):
        """Add boards found in earlier event logs (e.g. from before this list existed)."""
        known, new = {(r["mac"], r["completed_at"]) for r in self.rows}, []
        for path in sorted(glob.glob(os.path.join(root, "*", "events.log"))):
            open_runs = {}
            try:
                with open(path, errors="replace") as f:
                    for line in f:
                        m = RE_EVENT.match(line)
                        if not m:
                            continue
                        ts, ip, mac, msg = m.groups()
                        low = msg.lower()
                        run = open_runs.setdefault(mac, {"from": "", "start": "", "n": 0})
                        if low.startswith("firmware ") and "queued for upgrade" in low:
                            run["from"] = run["from"] or msg.split()[1]
                        elif low.startswith("flashing started"):
                            run["start"], run["n"] = run["start"] or ts, run["n"] + 1
                        elif low.startswith("complete - firmware now"):
                            del open_runs[mac]
                            if (mac, ts) not in known:
                                new.append(self._row(ts, ip, mac, run["from"], msg.split()[4].rstrip("."),
                                                     run["start"], run["n"]))
            except (OSError, IndexError, ValueError):
                continue
        if new:
            self.rows = sorted(self.rows + new, key=lambda r: r["completed_at"])
            self._save()

    @staticmethod
    def _row(done, ip, mac, old, new, start, attempts, note=""):
        mins = ""
        if start:
            mins = f"{(dt.datetime.fromisoformat(done) - dt.datetime.fromisoformat(start)).total_seconds() / 60:.1f}"
        return dict(zip(HISTORY_COLS, [done, ip, mac or "", old or "", new or "", start, mins,
                                       str(attempts or ""), note]))

    def _save(self):
        tmp = HISTORY_FILE + ".tmp"
        try:
            with open(tmp, "w", newline="") as f:
                w = csv.DictWriter(f, HISTORY_COLS)
                w.writeheader()
                w.writerows(self.rows)
            os.replace(tmp, HISTORY_FILE)
            give_to_user(HISTORY_FILE)
            self.error = None
        except OSError as e:
            self.error = str(e)

    def add(self, *fields):
        with self.lock:
            self.rows.append(self._row(*fields))
            self._save()

    def newest(self):
        with self.lock:
            return self.rows[::-1]

    def today(self):
        day = dt.date.today().isoformat()
        with self.lock:
            return sum(r["completed_at"].startswith(day) for r in self.rows)


# phase -> (start %, end %, label); the overall % moves through these ranges
PHASES = {
    "setup": (0, 3, "Setting Up NetBoot"),
    "netboot": (3, 15, "Booting From Network"),
    "ready": (15, 17, "Checking Readiness"),
    "upload": (17, 55, "Uploading Image"),
    "write": (55, 95, "Writing eMMC"),
    "finalize": (95, 97, "Finalizing"),
    "verify": (97, 99, "Verifying Reboot"),
}
PHASE_ORDER = list(PHASES)
NETBOOT_EST_S = 120          # typical time from "reboot into NetBoot" to SSH in the ramdisk
VERIFY_EST_S = 90            # typical time for the reboot into eMMC

PHASE_TIMES_FILE = os.path.join(SCRIPT_DIR, ".cache", "phase-times.json")
# first-guess seconds per phase; replaced by measured averages after each successful board
DEFAULT_PHASE_S = {"setup": 15, "netboot": 150, "ready": 15, "upload": 240, "write": 300, "finalize": 20, "verify": 90}


class PhaseTimes:
    """Average duration of every flash phase, learned from completed boards (persisted)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.avg, self.samples = dict(DEFAULT_PHASE_S), 0
        try:
            with open(PHASE_TIMES_FILE) as f:
                data = json.load(f)
            self.avg.update({k: float(v) for k, v in data.get("avg", {}).items() if k in DEFAULT_PHASE_S})
            self.samples = int(data.get("samples", 0))
        except (OSError, ValueError, TypeError):
            pass

    def learn(self, durations):
        with self.lock:
            w = 1 / min(self.samples + 1, 5)           # running mean over the first 5 boards, then moving average
            for k, v in durations.items():
                if k in self.avg and v > 0:
                    self.avg[k] = self.avg[k] * (1 - w) + v * w
            self.samples += 1
            try:
                os.makedirs(os.path.dirname(PHASE_TIMES_FILE), exist_ok=True)
                with open(PHASE_TIMES_FILE, "w") as f:
                    json.dump({"avg": self.avg, "samples": self.samples}, f, indent=1)
                give_to_user(os.path.dirname(PHASE_TIMES_FILE), PHASE_TIMES_FILE)
            except OSError:
                pass


RE_TQDM = re.compile(r"(\d{1,3})%\|")
RE_DD = re.compile(r"(\d{6,}) bytes .*copied")
RE_UPLOAD = re.compile(r"Uploading (\S+)")


class FlashProgress:
    """Turns one flash process's output into an overall 0-100 % (works for both engines)."""

    def __init__(self, sizer, times=None):
        self.sizer, self.times = sizer, times
        self.phase, self.phase_t = "setup", time.time()
        self.marks = {"setup": self.phase_t}  # phase -> start time
        self.sub = 0.0               # 0..1 inside the current phase
        self.next_line = 0
        self.upload_main = False     # uploading the eMMC image (not the small tRoot blob)
        self.image = None
        self.moved = self.phase_t    # last time the flash really advanced (not a spinner, not a clock)

    def _enter(self, phase):
        if PHASE_ORDER.index(phase) > PHASE_ORDER.index(self.phase):
            self.phase, self.phase_t, self.sub = phase, time.time(), 0.0
            self.marks[phase] = self.phase_t

    def feed(self, job):
        start, lines, partial, total = job.buf.since(self.next_line)
        self.next_line = total
        before = (self.phase, self.sub)
        for line in lines + ([partial] if partial else []):
            self._line(line)
            # upload / write move by their percentage (dd repeats its byte count while stalled); the other
            # phases by any real output line (a lone spinner character does not count)
            if self.phase not in ("upload", "write") and len(line.strip()) > 3:
                self.moved = time.time()
        if (self.phase, self.sub) != before:
            self.moved = time.time()
        if self.phase == "netboot":
            self.sub = max(self.sub, min(0.95, (time.time() - self.phase_t) / NETBOOT_EST_S))

    def _line(self, line):
        low = line.lower()
        if "step 2/4" in low or "reboot scheduled for" in low:
            self._enter("netboot")
        elif "step 3/4" in low or "probing ssh/transfer readiness" in low or "ssh is available on" in low:
            self._enter("ready")
        m = RE_UPLOAD.search(line)
        if m:
            self.upload_main = not m.group(1).endswith(".be")
            if self.upload_main:
                self.image = m.group(1)
                self.sizer.get(self.image)            # start measuring now; dd comes later
                self._enter("upload")
        if self.phase == "upload" and self.upload_main:
            t = RE_TQDM.search(line)
            if t:
                self.sub = max(self.sub, min(1.0, int(t.group(1)) / 100))
        if "preparing emmc" in low or "of=/dev/mmcblk0" in low:
            self._enter("write")
        d = RE_DD.search(line)
        if d:
            self._enter("write")
            raw = self.sizer.get(self.image)
            if raw:
                self.sub = max(self.sub, min(1.0, int(d.group(1)) / raw))
        if "finalizing emmc" in low:
            self._enter("finalize")
        if "flash completed" in low or "flash complete" in low:
            self._enter("finalize")
            self.sub = 1.0

    def stalled_for(self):
        """Seconds without real progress, counted only once the board is up in NetBoot (NetBoot itself has
        its own timeout inside the flash job)."""
        if self.phase in ("setup", "netboot"):
            return 0
        return time.time() - self.moved

    def verifying(self, since_flash_end):
        self._enter("verify")
        self.sub = min(0.95, since_flash_end / VERIFY_EST_S)

    def durations(self, end=None):
        """Measured seconds per phase (only phases seen from start to end)."""
        end = end or time.time()
        seen = [p for p in PHASE_ORDER if p in self.marks]
        out = {}
        for i, p in enumerate(seen):
            nxt = self.marks[seen[i + 1]] if i + 1 < len(seen) else end
            if i + 1 < len(seen) and PHASE_ORDER.index(seen[i + 1]) != PHASE_ORDER.index(p) + 1:
                continue                               # skipped a phase - duration is not clean
            out[p] = nxt - self.marks[p]
        return out

    def eta(self):
        """Estimated seconds until Done, or None."""
        avg = self.times.avg if self.times else DEFAULT_PHASE_S
        now = time.time()
        in_phase = now - self.phase_t
        if self.phase in ("upload", "write") and self.sub >= 0.03 and in_phase > 3:
            left = in_phase * (1 - self.sub) / self.sub  # measured rate
        else:
            left = max(avg[self.phase] - in_phase, avg[self.phase] * 0.1)
        for p in PHASE_ORDER[PHASE_ORDER.index(self.phase) + 1:]:
            left += avg[p]
        return left

    def percent(self):
        lo, hi, _ = PHASES[self.phase]
        return lo + (hi - lo) * self.sub

    def label(self):
        lo, hi, name = PHASES[self.phase]
        if self.phase in ("upload", "write") and self.sub > 0:
            return f"{name} {self.sub:.0%}"
        if self.phase == "write" and not self.sizer.get(self.image):
            return f"{name} (Measuring Image Size...)"
        return name


def fmt_eta(sec):
    sec = int(max(0, sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


# =========================================================================== child jobs
# These run in their own process (python SCRIPT --job ...), inside a PTY owned by the manager.


TFTP_RESEND_S = 1        # resend an unanswered block after this long...
TFTP_RETRIES = 90        # ...and give up on a silent board after this many resends


def patient_tftp_context(base):
    """Fix for tftpy / sima-cli when several boards download at once.

    The stock session never restarts its timer after a resend, so while other boards keep the server loop
    spinning, all retries are used up within milliseconds: one lost packet truncates that board's boot image
    (and it is still logged as "complete"). Here every resend gets its own full waiting time."""
    from tftpy import TftpTimeout
    import tftpy.TftpContexts as contexts

    # tftpy raises "Max duplicates reached" after 20 resends of one packet, and nothing catches it in the server
    # loop: one board that is unplugged mid-transfer would stop the TFTP server for every board. The session
    # already gives up after TFTP_RETRIES, so allow that many resends.
    contexts.MAX_DUPS = max(getattr(contexts, "MAX_DUPS", 20), TFTP_RETRIES + 10)

    class PatientContext(base):
        last_resend = 0.0

        def checkTimeout(self, now):
            if now - self.last_resend <= self.timeout:
                return
            if self.timeout_expectACK or now - self.last_update > self.timeout:
                self.last_resend = now
                raise TftpTimeout(f"No answer from {self.host} for {now - self.last_update:.0f} s")

        def end(self):
            if self.state is not None and self.fileobj is not None and not self.fileobj.closed:
                size = os.fstat(self.fileobj.fileno()).st_size
                print(f"[{time.strftime('%H:%M:%S')}] TFTP: Transfer to {self.host} INCOMPLETE - the board stopped "
                      f"answering after {self.metrics.bytes} of {size} bytes (ignore 'complete' below)", flush=True)
            super().end()

    return PatientContext


def job_tftp(a):
    """Prepare the NetBoot images and serve them over TFTP to every board."""
    import logging
    from sima_cli.update import netboot as nb

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    print(f"== Preparing NetBoot Images for {a.target} (Downloaded Once, Then Cached) ==", flush=True)
    assets = nb._prepare_netboot_assets(a.target, "modalix", "elxr", False, "headless")
    if not os.path.isfile(os.path.join(assets.tftp_root, "netboot.scr.uimg")):
        raise RuntimeError("netboot archive is missing netboot.scr.uimg")
    if not assets.emmc_image_paths:
        raise RuntimeError("no eMMC image was prepared")
    print(f"TFTP Root : {assets.tftp_root}")
    print(f"eMMC Image: {assets.emmc_image_paths}")
    print(f"tRoot     : {assets.troot_image_path}", flush=True)
    lease = nb._acquire_cache_lease(assets.cache_dir)

    class LoggingClients:
        """Minimal client manager: the flash processes do the per-board work."""
        def __init__(self):
            self.shutdown_event = threading.Event()
            self.seen = {}

        def add_client(self, ip, filename):
            now = time.time()
            if now - self.seen.get((ip, filename), 0) > 30:
                print(f"[{time.strftime('%H:%M:%S')}] TFTP: {ip} Is Downloading {filename}", flush=True)
            self.seen[(ip, filename)] = now

        def record_transfer_progress(self, *args):
            pass

        def shutdown(self):
            self.shutdown_event.set()

    nb.TftpContextServer = patient_tftp_context(nb.TftpContextServer)
    server = nb.InteractiveTftpServer(tftproot=assets.tftp_root, client_manager=LoggingClients())
    errors = []

    def serve():
        try:
            server.listen("0.0.0.0", 69, timeout=TFTP_RESEND_S, retries=TFTP_RETRIES)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while not server.is_running.wait(0.05):
        if errors:
            raise RuntimeError(f"TFTP server failed to start: {errors[0]} "
                               f"(is another sima-cli netboot session running?)")
        if time.monotonic() > deadline:
            raise RuntimeError("TFTP server did not become ready")

    tmp = a.assets + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"emmc": assets.emmc_image_paths, "troot": assets.troot_image_path,
                   "tftp_root": assets.tftp_root}, f)
    os.replace(tmp, a.assets)
    print("== TFTP Server Listening on UDP 69 - Ready for Boards ==", flush=True)

    stop = threading.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    while not stop.is_set() and t.is_alive():
        stop.wait(1)
    server.stop(now=True)
    nb._release_cache_lease(lease)
    try:
        os.unlink(a.assets)
    except OSError:
        pass
    if not stop.is_set():
        raise RuntimeError(f"TFTP server stopped unexpectedly: {errors[0] if errors else '?'}")
    print("TFTP Server Stopped.", flush=True)


def job_flash(a):
    """Convert one board: U-Boot NetBoot setup -> wait for NetBoot -> flash eMMC -> reboot."""
    import paramiko
    from sima_cli.update import netboot as nb
    from sima_cli.update import netboot_device as nd
    from sima_cli.discover.identity import read_neighbors, valid_mac

    def say(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {title_case(msg)}", flush=True)

    with open(a.assets) as f:
        assets = json.load(f)

    class Session:                     # what flash_emmc needs from a client manager
        shutdown_event = threading.Event()
        skip_troot = False

    def remote(host, cmd):
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            ssh.connect(host, username=a.user, password=a.password, timeout=5, banner_timeout=5,
                        auth_timeout=5, allow_agent=False, look_for_keys=False)
            _, out, _ = ssh.exec_command(cmd, timeout=10)
            return out.read(65536).decode(errors="replace")
        except Exception:  # noqa: BLE001
            return None
        finally:
            ssh.close()

    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: (Session.shutdown_event.set(), sys.exit(130)))

    ip, cfg = a.ip, None
    if a.recovery:
        say(f"{ip} is already running the NetBoot ramdisk - skipping to the eMMC flash")
        target = ip
    else:
        say(f"== Step 1/4: configure U-Boot on {ip} to NetBoot from this host ==")
        cfg = nd.NetbootConfiguration(ip)
        server_ip = nd.server_address(ip)
        say(f"TFTP server address for this board: {server_ip}")
        if not nd.configure_and_reboot(ip, server_ip, autoflash=True, configuration=cfg,
                                       auto_confirm_setup=True):
            raise RuntimeError("NetBoot setup was skipped or failed - the board was not changed")
        mac = valid_mac(cfg.hardware_address)
        if not mac:
            raise RuntimeError("could not read the board's MAC address")
        say(f"Board MAC {mac}; reboot into NetBoot scheduled.")

        say("== Step 2/4: waiting for the board to boot from the network ==")
        t_down = time.time() + 90
        while time.time() < t_down and port_open(ip):
            time.sleep(2)
        deadline = time.time() + a.netboot_timeout
        target, last_note = None, 0
        while target is None and time.time() < deadline:
            cands = [ip] + [n["ip"] for n in read_neighbors() if n.get("mac") == mac and n["ip"] != ip]
            for c in dict.fromkeys(cands):
                if not port_open(c):
                    continue
                out = remote(c, "cat /sys/class/net/*/address; echo @@; cat /proc/cmdline")
                if not out or "@@" not in out:
                    continue
                macs, cmdline = out.split("@@", 1)
                if mac not in {valid_mac(m.strip()) for m in macs.split()}:
                    continue
                if "root=/dev/ram0" in cmdline.split():
                    target = c
                    break
                if time.time() - last_note > 60:
                    say(f"{c} answered but is not in the NetBoot ramdisk yet (still rebooting?)")
                    last_note = time.time()
            if target is None:
                time.sleep(5)
        if target is None:
            raise RuntimeError(f"timed out after {a.netboot_timeout}s waiting for NetBoot. U-Boot on the "
                               f"board still points at NetBoot - keep the manager running and power-cycle "
                               f"the board; it will be picked up again.")
        say(f"Board is up in the NetBoot environment at {target}")

    say("== Step 3/4: checking flash readiness ==")
    nb._wait_for_flash_readiness(target, Session.shutdown_event, deadline=time.monotonic() + 180)

    say("== Step 4/4: writing the image to eMMC (do NOT unplug) ==")
    ok = nb.flash_emmc(Session, assets["emmc"], override_ip=target, troot_image_path=assets["troot"],
                       configuration=cfg, manual_reboot=False, transfer_attempts=3)
    if not ok:
        raise RuntimeError("eMMC flash failed")
    nb._schedule_reboot_into_emmc(target)
    say("FLASH COMPLETE - reboot into eMMC scheduled. The manager will verify the new firmware.")


def run_job(a):
    try:
        if a.job == "tftp":
            job_tftp(a)
        elif a.job == "flash":
            job_flash(a)
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001  (click exceptions etc.)
        msg = getattr(e, "format_message", None)
        print(f"\nError: {type(e).__name__}: {msg() if msg else e}", flush=True)
        sys.exit(1)
    sys.exit(0)


# =========================================================================== PTY processes

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


class TermBuffer:
    """Tiny terminal model: handles \\n, \\r (progress bars), \\b, tabs; strips ANSI codes."""

    def __init__(self, maxlines=5000, on_line=None):
        self.lines = collections.deque(maxlen=maxlines)
        self.total = 0                      # lines ever committed (absolute index)
        self.cur, self.col = [], 0
        self.pending = ""
        self.lock = threading.Lock()
        self.on_line = on_line
        self.version = 0

    def feed(self, text):
        text = self.pending + text
        self.pending = ""
        esc = text.rfind("\x1b")
        if esc != -1 and not ANSI_RE.match(text, esc) and len(text) - esc < 64:
            text, self.pending = text[:esc], text[esc:]
        text = ANSI_RE.sub("", text)
        with self.lock:
            for ch in text:
                if ch == "\n":
                    line = "".join(self.cur).rstrip()
                    self.lines.append(line)
                    self.total += 1
                    if self.on_line:
                        self.on_line(line)
                    self.cur, self.col = [], 0
                elif ch == "\r":
                    self.col = 0
                elif ch == "\b":
                    self.col = max(0, self.col - 1)
                elif ch == "\t":
                    for _ in range(8 - self.col % 8):
                        self._put(" ")
                elif ch >= " " or ch == "\x00":
                    if ch != "\x00":
                        self._put(ch)
            self.version += 1

    def _put(self, ch):
        if self.col < len(self.cur):
            self.cur[self.col] = ch
        else:
            self.cur.append(ch)
        self.col += 1

    def snapshot(self):
        with self.lock:
            out = list(self.lines)
            if self.cur:
                out.append("".join(self.cur).rstrip())
            return out

    def since(self, n):
        """Committed lines with absolute index >= n, plus the current (unfinished) line."""
        with self.lock:
            first = self.total - len(self.lines)
            start = max(n, first)
            lines = list(self.lines)[start - first:] if start < self.total else []
            return start, lines, "".join(self.cur).rstrip(), self.total

    def last_line(self):
        with self.lock:
            if self.cur and "".join(self.cur).strip():
                return "".join(self.cur).strip()
            for l in reversed(self.lines):
                if l.strip():
                    return l.strip()
        return ""


class Job:
    """A child process attached to its own pseudo-terminal."""
    _ids = iter(range(1, 10 ** 9))
    activity = threading.Condition()         # notified on output / exit of any job (web terminals wait on it)
    RAW_MAX = 1 << 20                        # unprocessed output kept per job, for the web terminals

    def __init__(self, name, cmd, logpath, on_exit=None, env=None, size=(40, 120)):
        self.id = next(Job._ids)
        self.name, self.cmd, self.logpath, self.on_exit = name, cmd, logpath, on_exit
        self.started = time.time()
        self.ended = None
        self.returncode = None
        self.logf = open(logpath, "a", buffering=1)
        self.logf.write(f"### {dt.datetime.now().isoformat(timespec='seconds')} $ {' '.join(cmd)}\n")
        self.buf = TermBuffer(on_line=lambda l: self.logf.write(l + "\n"))
        self.raw, self.raw_start = bytearray(), 0
        master, slave = pty.openpty()
        self.set_size(*size, fd=slave)
        e = dict(os.environ)
        e.update({"TERM": "dumb", "NO_COLOR": "1", "PYTHONUNBUFFERED": "1",
                  "COLUMNS": str(size[1]), "LINES": str(size[0])})
        e.update(env or {})
        e = {k: v for k, v in e.items() if v != ""}
        self.proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=e,
                                     start_new_session=True, close_fds=True, cwd=SCRIPT_DIR)
        os.close(slave)
        self.master = master
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        threading.Thread(target=self._reader, daemon=True).start()

    def set_size(self, rows, cols, fd=None):
        try:
            fcntl.ioctl(fd if fd is not None else self.master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(rows, 5), max(cols, 20), 0, 0))
        except (OSError, AttributeError):
            pass

    @property
    def running(self):
        return self.returncode is None

    def _reader(self):
        while True:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                break
            if not data:
                break
            self.feed_raw(data)
            self.buf.feed(self.decoder.decode(data))
        self.returncode = self.proc.wait()
        self.feed_raw(f"\r\n\x1b[0;90m[process exited with code {self.returncode}]\x1b[0m\r\n".encode())
        self.ended = time.time()
        self.buf.feed(self.decoder.decode(b"", final=True) + "\n")
        self.buf.feed(f"[process exited with code {self.returncode}]\n")
        try:
            os.close(self.master)
        except OSError:
            pass
        self.logf.close()
        if self.on_exit:
            try:
                self.on_exit(self)
            except Exception:  # noqa: BLE001
                pass
        with Job.activity:
            Job.activity.notify_all()

    def feed_raw(self, data):
        with Job.activity:
            self.raw += data
            if len(self.raw) > self.RAW_MAX * 5 // 4:
                cut = len(self.raw) - self.RAW_MAX
                cut = max(cut, self.raw.find(b"\n", cut) + 1)          # continue at a line start
                del self.raw[:cut]
                self.raw_start += cut
            Job.activity.notify_all()

    def raw_since(self, n):
        """(bytes from absolute offset n, next offset); call with Job.activity held."""
        n = min(max(n, self.raw_start), self.raw_start + len(self.raw))
        return bytes(self.raw[n - self.raw_start:]), self.raw_start + len(self.raw)

    def send(self, data):
        if self.running:
            try:
                os.write(self.master, data)
            except OSError:
                pass

    def signal(self, sig):
        if self.running:
            try:
                os.killpg(self.proc.pid, sig)
            except OSError:
                pass

    def status(self):
        if self.running:
            return "running"
        return "ok" if self.returncode == 0 else f"exit {self.returncode}"

    def status_label(self):
        return title_case(self.status())


# =========================================================================== manager

BOOTING, CHECKING, UP_TO_DATE, QUEUED = "booting", "checking", "up-to-date", "queued"
FLASHING, VERIFYING, DONE, FAILED = "flashing", "verifying", "DONE", "FAILED"
TOO_OLD, NOT_SIMA, LOGIN_FAILED = "needs-2.1.3", "not-modalix", "login-failed"
IN_NETBOOT, UNPLUGGED = "in-netboot", "UNPLUGGED"
STATE_LABEL = {
    BOOTING: "Booting", CHECKING: "Checking", UP_TO_DATE: "Up to Date", QUEUED: "Queued",
    FLASHING: "Flashing", VERIFYING: "Verifying", DONE: "Done", FAILED: "Failed",
    TOO_OLD: "Needs 2.1.3", NOT_SIMA: "Not Modalix", LOGIN_FAILED: "Login Failed",
    IN_NETBOOT: "In NetBoot", UNPLUGGED: "Unplugged",
}


def state_label(state):
    return STATE_LABEL.get(state, title_case(state))
STICKY = {FLASHING, VERIFYING, QUEUED}      # a short absence here is expected (reboots)


class Device:
    def __init__(self, key, ip, mac):
        self.key, self.ip, self.mac = key, ip, mac
        self.state = BOOTING
        self.note = "waiting for SSH"
        self.version_raw = None
        self.model = ""
        self.first_seen = time.time()
        self.last_seen = time.time()
        self.missing_scans = 0
        self.next_check = 0.0
        self.flash_start = self.flash_end = None
        self.went_offline = False
        self.verify_deadline = None
        self.recovery = False
        self.gone_at = None
        self.jobs = []
        self.retrying = False            # waiting to be picked up again after a failed / interrupted flash
        self.retry_deadline = None       # give up on the retry if the board is not reachable by then
        self.done_at = None              # when it became Done / Up to Date (for auto-eviction)
        self.progress = None             # FlashProgress while flashing / verifying
        self.link = None                 # (iface, Mb/s, duplex) on the board
        self.tx_bps = 0.0                # host -> board right now (image copy)
        self.peak_bps = 0.0
        self.flash_bytes = 0.0           # bytes sent to it during the current flash
        self.flash_active_s = 0          # seconds with real traffic during the flash

    def name(self):
        return f"{self.ip} ({self.mac})" if self.mac else self.ip


class Manager:
    job_class = Job

    def __init__(self, args):
        self.a = args
        self.target = tuple(int(x) for x in args.target.split("."))
        self.min_src = tuple(int(x) for x in args.min_version.split("."))
        self.devices = {}
        self.queue = []
        self.jobs = []
        self.lock = threading.RLock()
        self.events = collections.deque(maxlen=2000)
        self.events_version = 0
        self.events_lock = threading.Lock()
        self.job_python = args.sima_python or sys.executable   # child jobs import sima_cli
        self.web_url = None
        self.stop = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=16)
        self.exclude = local_ips() | set(args.exclude or [])
        self.state_dir = tempfile.mkdtemp(prefix="modalix-upgrade-")
        self.assets_path = os.path.join(self.state_dir, "assets.json")
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.logs_dir = os.path.join(args.logs_dir or os.path.join(SCRIPT_DIR, "logs"), stamp)
        os.makedirs(self.logs_dir, exist_ok=True)
        self.event_log_path = os.path.join(self.logs_dir, "events.log")
        self.event_log = open(self.event_log_path, "a", buffering=1)
        self.server_job = None
        self.completed = 0
        self.failed_keys = set()         # boards whose last attempt failed (cleared once they complete)
        self.forced = set()              # boards with a forced reflash pending: flashed even when already on 3.x
        self.vouched = set()             # MAC outside the prefixes, but SSH showed a Modalix: treated as a board
        self.attempts = {}               # key -> automatic retries used
        self.online = {}                 # key -> (ip, last time it answered), including evicted boards
        self.others = {}                 # key -> dict(ip, mac, vendor, reason, seen): not a Modalix, ignored
        self.upgraded = {}               # key -> firmware of boards seen on the new version
        self.boot_id = f"{os.getpid()}-{time.time():.3f}"    # changes on every (re)start
        self.restart_pending = False     # restart requested, waiting for busy boards to finish
        self.restarting = False          # main() re-executes the program after a clean shutdown
        self.history = History(os.path.dirname(self.logs_dir))
        self.runs = {}                   # key -> {"from", "start", "n"}: the upgrade in progress
        self.interrupted = set()         # boards that dropped off the network mid-upgrade
        self.pty_size = (40, 120)
        self.headless = args.headless
        self.shared = args.engine == "shared"
        self.parallel = args.parallel if self.shared else 1
        self.scan_error = None
        self.netmon = NetMonitor(args.subnet)
        self.ignored = {}                # evicted keys -> consecutive scans missing
        self.sizer = ImageSizer()
        self.phase_times = PhaseTimes()

    # ---------------------------------------------------------------- events
    def event(self, msg, level="info"):
        ts = dt.datetime.now().strftime("%H:%M:%S")
        msg = title_case(msg)
        with self.events_lock:
            self.events.append((ts, msg, level))
            self.events_version += 1
        if not os.path.exists(self.event_log_path):     # log folder deleted while running: recreate it
            try:
                self._ensure_logs_dir()
                self.event_log = open(self.event_log_path, "a", buffering=1)
                self.event_log.write(f"[{dt.datetime.now().isoformat(timespec='seconds')}] WARN  "
                                     f"Log folder was deleted while running - recreated; earlier entries are lost\n")
            except OSError:
                pass
        self.event_log.write(f"[{dt.datetime.now().isoformat(timespec='seconds')}] {level.upper():5} {msg}\n")
        if self.headless:
            print(f"[{ts}] {msg}", flush=True)

    @property
    def failed(self):
        return len(self.failed_keys)

    @staticmethod
    def label_of(d):
        return "Retrying" if d.retrying and d.state in (BOOTING, CHECKING) else state_label(d.state)

    @staticmethod
    def in_grace(d):
        """Board is expected to reboot: a long absence does not mean it was unplugged."""
        return d.state in (FLASHING, VERIFYING) or (d.retrying and d.state in (BOOTING, CHECKING))

    def _record_done(self, d, raw, now):
        def iso(t):
            return dt.datetime.fromtimestamp(t).isoformat(timespec="seconds")
        run = self.runs.get(d.key, {})
        self.history.add(iso(now), d.ip, d.mac, run.get("from"), raw,
                         iso(run["start"]) if run else "", run.get("n"))
        if self.history.error:
            self.event(f"could not save {HISTORY_FILE}: {self.history.error}", "warn")

    def _finished(self, d):
        self.runs.pop(d.key, None)
        self.failed_keys.discard(d.key)
        self.attempts.pop(d.key, None)
        self.interrupted.discard(d.key)
        self.forced.discard(d.key)
        d.retrying = False

    def _begin_retry(self, d, delay, note):
        """Back to the start: _check() then finds out what the board is running and picks the right path
        (NetBoot ramdisk -> straight to the eMMC write, 2.1.x -> full conversion, 3.x -> done)."""
        now = time.time()
        d.state, d.note, d.retrying = BOOTING, note, True
        d.next_check, d.retry_deadline = now + delay, now + self.a.netboot_timeout

    def _retry_or_fail(self, d, why):
        used, limit = self.attempts.get(d.key, 0), self.a.retries
        if used < limit:
            self.attempts[d.key] = used + 1
            self._begin_retry(d, RETRY_DELAY_S, f"retry {used + 1} of {limit} - {why}")
            self.dev_event(d, f"{why} - automatic retry {used + 1} of {limit} in {RETRY_DELAY_S} s. "
                              f"Do NOT unplug.", "warn")
            return
        self.attempts.pop(d.key, None)
        d.state, d.note, d.retrying = FAILED, why, False
        self.failed_keys.add(d.key)
        self.dev_event(d, f"FAILED{f' after {limit} retries' if limit else ''}: {why}. Open its process to see why, "
                          f"then use Retry or power-cycle the board.", "error")

    def retry(self, key, source="cli"):
        """Manual retry of a Failed board (with a fresh set of automatic retries)."""
        with self.lock:
            d = self.devices.get(key)
            if d is None:
                return False, "No Such Board"
            if d.state != FAILED:
                return False, "Only a Failed Board Can Be Retried"
            self.attempts.pop(key, None)
            self._begin_retry(d, 0, "manual retry - waiting for SSH")
            self.dev_event(d, f"manual retry ({source})")
            return True, ""

    REFLASHABLE = (UP_TO_DATE, DONE, FAILED, TOO_OLD, IN_NETBOOT)

    def reflash(self, key, source="cli"):
        """Force a full NetBoot + flash of a board, whatever firmware it runs (also one whose row was cleared)."""
        if self.a.dry_run:
            return False, "Dry Run - Nothing Is Flashed"
        with self.lock:
            d = self.devices.get(key)
            if d is None:
                ip, seen = self.online.get(key, (None, 0))
                if ip is None or time.time() - seen > max(10, 3 * self.a.interval):
                    return False, "That Board Is Not on the Network Right Now"
                self.ignored.pop(key, None)                   # cleared / evicted: bring it back
                d = Device(key, ip, key if ":" in key else None)
                d.version_raw = self.upgraded.get(key)
                self.devices[key] = d
            if d.state in (FLASHING, VERIFYING, QUEUED):
                return False, f"{d.ip} Is Already {state_label(d.state)}"
            if d.state in (BOOTING, CHECKING):      # (also a cleared board just re-added): the check queues it
                self.forced.add(key)
                self.dev_event(d, f"forced reflash ({source}): queued to flash {self.a.target} again once it answers "
                                  f"on SSH. Do NOT unplug.")
                return True, ""
            if d.state not in self.REFLASHABLE:
                return False, f"{d.ip} Is {state_label(d.state)} - It Cannot Be Reflashed Right Now"
            self.attempts.pop(key, None)
            self.failed_keys.discard(key)
            self.upgraded.pop(key, None)
            self.forced.add(key)
            d.done_at, d.retrying, d.progress = None, False, None
            self._enqueue(d, f"forced reflash ({source}): firmware {d.version_raw or '?'} -> queued to flash "
                             f"{self.a.target} again. Do NOT unplug.", recovery=d.state == IN_NETBOOT)
            return True, ""

    def eta_of(self, d):
        """Seconds left for this board, or None."""
        if d.state in (FLASHING, VERIFYING) and d.progress is not None:
            return d.progress.eta()
        if d.state == QUEUED:
            return sum(self.phase_times.avg.values())   # one full run once a slot frees up
        return None

    @staticmethod
    def progress_of(d):
        """(percent or None, phase label) for display."""
        if d.state in (DONE, UP_TO_DATE):
            return 100.0, "Complete"
        if d.state == QUEUED:
            return 0.0, "Queued"
        if d.progress is not None and d.state in (FLASHING, VERIFYING, FAILED, UNPLUGGED):
            return d.progress.percent(), d.progress.label()
        return None, ""

    def note_label(self, d):
        note = d.note if d.state == FLASHING else title_case(d.note)
        if d.state in (DONE, UP_TO_DATE) and d.done_at and self.a.done_evict > 0:
            left = max(0, int(self.a.done_evict - (time.time() - d.done_at)))
            note += f" · Clears in {left} s"
        if self.in_grace(d) and d.missing_scans >= self.a.missing_scans:
            gone = int(time.time() - d.last_seen)
            left = max(0, self.a.missing_timeout - gone)
            note = f"Not Responding for {gone} s (Rebooting? Unplugged in {left} s) · " + note
        return note

    def server_label(self):
        return title_case(self.server_state())

    def dev_event(self, d, msg, level="info"):
        self.event(f"{d.name()}: {msg}", level)

    # ---------------------------------------------------------------- jobs
    def _ensure_logs_dir(self):
        if not os.path.isdir(self.logs_dir):
            os.makedirs(self.logs_dir, exist_ok=True)
            give_to_user(os.path.dirname(self.logs_dir), self.logs_dir)

    def new_job(self, name, cmd, logname, on_exit=None, env=None):
        self._ensure_logs_dir()
        job = Job(name, cmd, os.path.join(self.logs_dir, logname), on_exit=on_exit, env=env, size=self.pty_size)
        with self.lock:
            self.jobs.append(job)
        return job

    def start_server(self):
        if not self.shared or self.a.dry_run:
            return
        if self.server_job and self.server_job.running:
            return
        cmd = [self.job_python, SCRIPT, "--job", "tftp", "--target", self.a.target,
               "--assets", self.assets_path]
        self.server_job = self.new_job("TFTP Server", cmd, "tftp-server.log", on_exit=self._server_exit)
        self.event("TFTP server process started (preparing images; press 's' to watch)")

    def _server_exit(self, job):
        if self.stop.is_set() or self.restarting:
            return
        now = time.time()
        self.server_exits = [t for t in getattr(self, "server_exits", []) if now - t < 600] + [now]
        if len(self.server_exits) <= 3:          # restart it on its own; give up if it keeps dying
            self.event(f"TFTP server process exited ({job.status()}) - restarting it automatically in 3 s "
                       f"(output: {os.path.basename(job.logpath)})", "warn")
            threading.Timer(3, lambda: None if self.stop.is_set() else self.start_server()).start()
            return
        self.event(f"TFTP server process exited ({job.status()}) 4 times in 10 min - no new flashes will start. "
                   f"Press 'T' to see why, 'R' to restart it.", "error")

    def server_state(self):
        if not self.shared:
            return "stock sima-cli"
        if self.a.dry_run:
            return "off (dry run)"
        j = self.server_job
        if j is None:
            return "not started"
        if not j.running:
            return f"STOPPED ({j.status()})"
        return "ready" if os.path.exists(self.assets_path) else "preparing images..."

    # ---------------------------------------------------------------- probing
    def _vouch(self, key, ip, mac):
        """Unknown-vendor MAC: is it a Modalix anyway? (Runs in the pool, never under the lock.)"""
        r = ssh_probe(ip, self.a.user, self.a.password) if port_open(ip) else None
        with self.lock:
            o = self.others.get(key)
            if o is None:
                return
            if r and r["ok"] and r["buildinfo"] and "modalix" in (r["buildinfo"] + r["model"]).lower():
                self.vouched.add(key)
                del self.others[key]           # the next scan lists it as a board
                self.event(f"{ip} ({mac}): MAC Is Not a SiMa.ai Address, but SSH Shows a Modalix - Checking It as a "
                           f"Board. Its MAC Is Probably Mis-Programmed (SiMa.ai Boards Start With 68:e1:54)", "warn")
            elif r is None or not r["ok"]:
                o["reason"] = "MAC Vendor Unknown - " + ("No SSH" if r is None else "SSH Login Failed")
                o["next_vouch"] = time.time() + 30          # may still be booting: look again soon
            else:
                o["reason"], o["sticky"] = "MAC Vendor Unknown - SSH Works but It Is Not a Modalix", True
                self.event(f"{ip} ({mac}): Not a Modalix (Unknown Vendor) - Ignored", "info")

    def _probe(self, d):
        """Is SSH up? Runs in the pool: a board that does not answer must never hold the lock (it would stall
        the dashboards and the web terminals for up to 1.5 s on every scan)."""
        up = port_open(d.ip)
        with self.lock:
            if self.devices.get(d.key) is not d or d.state not in (VERIFYING, BOOTING, LOGIN_FAILED):
                return
            if not up:
                if d.state == VERIFYING:
                    d.went_offline = True
                d.next_check = time.time() + self.a.interval
                return
            if d.state == BOOTING:
                d.state, d.note = CHECKING, "reading /etc/buildinfo"
        self._check(d)

    def _check(self, d):
        with self.lock:
            ip, state = d.ip, d.state
        r = ssh_probe(ip, self.a.user, self.a.password)
        with self.lock:
            if d.state in (FLASHING, QUEUED, UNPLUGGED) or self.devices.get(d.key) is not d:
                return
            now = time.time()
            if not r["ok"]:
                if state == VERIFYING:
                    d.next_check = now + self.a.interval
                    return
                if r.get("auth"):
                    if d.state != LOGIN_FAILED:
                        d.state, d.note = LOGIN_FAILED, f"SSH login as '{self.a.user}' refused"
                        self.dev_event(d, f"SSH login as '{self.a.user}' failed - retrying every 30 s", "warn")
                    d.next_check = now + 30
                else:
                    d.state = BOOTING
                    if not d.retrying:
                        d.note = "waiting for SSH"
                    d.next_check = now + self.a.interval
                return

            ver, raw = parse_version(r["buildinfo"])
            d.version_raw, d.model = raw, r["model"]
            if ver and ver[0] >= self.target[0] and not r["netboot"]:
                self.upgraded[d.key] = raw
            else:
                self.upgraded.pop(d.key, None)
            if r.get("link") and r["link"] != d.link:
                d.link = r["link"]
                if d.link[1] < 1000 and state != VERIFYING:
                    self.dev_event(d, f"Board link {d.link[0]} negotiated only {d.link[1]} Mb/s - not gigabit "
                                   f"(check the cable / switch port)", "warn")

            if state == VERIFYING:
                since = now - (d.flash_end or now)
                rebooted = not r["netboot"] and (
                    d.went_offline or (r["uptime"] == r["uptime"] and r["uptime"] < since))
                if ver and ver[0] >= self.target[0] and rebooted:
                    d.state, d.note = DONE, "Update Complete - Unplug Now"
                    d.done_at = now
                    self.completed += 1
                    self._record_done(d, raw, now)
                    self._finished(d)
                    if d.progress is not None and not self.a.dry_run:
                        self.phase_times.learn(d.progress.durations(now))
                    self.dev_event(d, f"COMPLETE - firmware now {raw}. You can UNPLUG this board now.", "done")
                else:
                    d.note = "waiting for reboot into new firmware"
                    d.next_check = now + self.a.interval
                return

            if r["netboot"]:
                # Running the NetBoot ramdisk without us: an earlier run was interrupted.
                if self.a.dry_run or not self.shared:
                    d.state = IN_NETBOOT
                    d.note = "stuck in NetBoot ramdisk (eMMC not flashed)"
                    self.dev_event(d, "is in the NetBoot ramdisk but its eMMC was never flashed"
                                   + (" (would flash it)" if self.a.dry_run else
                                      " - use the shared engine to recover it"), "warn")
                else:
                    self._enqueue(d, "in NetBoot ramdisk (eMMC not flashed) -> queued to flash", True)
                return

            is_modalix = "modalix" in (r["buildinfo"] + r["model"]).lower()
            if not r["buildinfo"] or not is_modalix:
                d.state, d.note = NOT_SIMA, d.model or "no /etc/buildinfo"
                self.others[d.key] = {"ip": d.ip, "mac": d.mac, "vendor": mac_vendor(d.mac), "sticky": True,
                                      "seen": now, "reason": "SSH Works but It Is Not a Modalix"
                                                            + (f" ({d.model})" if d.model else "")}
                del self.devices[d.key]
                self.dev_event(d, "Not a Modalix (no Modalix /etc/buildinfo) - Ignored", "info")
                return
                self.dev_event(d, f"not a Modalix board ({d.note}) - ignored")
                return
            if ver is None:
                d.state, d.note = FAILED, "cannot parse /etc/buildinfo"
                self.dev_event(d, d.note, "error")
                return
            if d.key in self.forced and not self.a.dry_run:     # forced reflash not finished yet: flash again
                d.version_raw = raw
                self._enqueue(d, f"firmware {raw} - forced reflash still pending -> queued for {self.a.target}")
            elif ver[0] >= self.target[0] and (d.key in self.attempts or d.key in self.interrupted
                                               or d.key in self.failed_keys):
                d.state, d.note = DONE, "Update Complete - Unplug Now"      # came back after an interruption
                d.done_at = now
                self.completed += 1
                self._record_done(d, raw, now)
                self._finished(d)
                self.dev_event(d, f"COMPLETE - firmware now {raw}. You can UNPLUG this board now.", "done")
            elif ver[0] >= self.target[0]:
                d.state, d.note = UP_TO_DATE, "already on 3.x - safe to unplug"
                d.done_at = now
                self.dev_event(d, f"firmware {raw} - already up to date, safe to unplug", "done")
            elif ver < self.min_src and not self.a.allow_older:
                d.state = TOO_OLD
                d.note = f"update to {vstr(self.min_src)} first (sima-cli update on board)"
                self.dev_event(d, f"firmware {raw} is older than {vstr(self.min_src)}: run 'sima-cli update' "
                               f"on the board first (guide step 1), or restart with --allow-older", "warn")
            elif self.a.dry_run:
                d.state, d.note = UP_TO_DATE, f"would upgrade {raw} -> {self.a.target} (dry run)"
                self.dev_event(d, d.note)
            else:
                self._enqueue(d, f"firmware {raw} -> queued for upgrade to {self.a.target}")

    def _enqueue(self, d, msg, recovery=False):
        d.recovery = recovery
        d.state, d.note = QUEUED, "waiting for a free flash slot"
        if d.key not in self.queue:
            self.queue.append(d.key)
        self.dev_event(d, msg)

    # ---------------------------------------------------------------- flashing
    def dispatch(self):
        with self.lock:
            if self.a.dry_run or self.restart_pending:
                return
            if self.shared and self.server_state() != "ready":
                return
            running = sum(1 for d in self.devices.values() if d.state == FLASHING)
            while self.queue and running < self.parallel:
                key = self.queue.pop(0)
                d = self.devices.get(key)
                if d is None or d.state != QUEUED:
                    continue
                self._start_flash(d)
                running += 1

    def _start_flash(self, d):
        if self.shared:
            cmd = [self.job_python, SCRIPT, "--job", "flash", "--ip", d.ip, "--assets", self.assets_path,
                   "--user", self.a.user, "--password", self.a.password,
                   "--netboot-timeout", str(self.a.netboot_timeout)]
            if d.recovery:
                cmd.append("--recovery")
        else:
            cmd = [self.a.sima_cli, "bootimg", "-v", self.a.target, "--netboot",
                   "--devkit", d.ip, "--autoflash", "--yes"]
        stamp = dt.datetime.now().strftime("%H%M%S")
        logname = f"flash-{d.ip}-{(d.mac or 'nomac').replace(':', '')}-{stamp}.log"
        d.state, d.note = FLASHING, "starting..."
        d.stall_why = None
        d.flash_start, d.went_offline = time.time(), False
        d.flash_bytes, d.flash_active_s, d.peak_bps = 0.0, 0, 0.0
        d.progress = FlashProgress(self.sizer, self.phase_times)
        try:
            job = self.new_job(f"Flash {d.ip}", cmd, logname, on_exit=lambda j, d=d: self._flash_exit(d, j))
        except Exception as e:  # noqa: BLE001 - never leave a board stuck in "Flashing" with no process
            self._retry_or_fail(d, f"could not start the flash ({type(e).__name__}: {e})")
            return
        d.jobs.append(job)
        run = self.runs.setdefault(d.key, {"from": "" if d.recovery else d.version_raw, "start": d.flash_start, "n": 0})
        run["n"] += 1
        self.dev_event(d, f"FLASHING started -> {self.a.target}. Do NOT unplug. (Enter on its row to watch)",
                       "flash")

    def settings(self):
        """Current settings for the UIs (password masked)."""
        items = []
        for key, label, typ, lo, hi, hlp in SETTINGS:
            v = getattr(self.a, key)
            items.append({"key": key, "label": label, "type": typ, "min": lo, "max": hi, "help": hlp,
                          "value": ("•" * 8 if v else "") if typ == "password" else v})
        fixed = [("Target Firmware", self.a.target), ("Subnet", self.a.subnet),
                 ("Engine", title_case(self.a.engine)), ("Dry Run", "Yes" if self.a.dry_run else "No"),
                 ("Logs", self.logs_dir), ("Settings File", SETTINGS_FILE)]
        return {"items": items, "fixed": [{"label": k, "value": v} for k, v in fixed]}

    def update_setting(self, key, raw, source="cli"):
        """Change one setting live; returns (ok, message)."""
        if key not in SETTINGS_BY_KEY:
            return False, "Unknown Setting"
        try:
            value = parse_setting(key, raw)
        except ValueError as e:
            return False, str(e)
        with self.lock:
            old = getattr(self.a, key)
            setattr(self.a, key, value)
            if key == "parallel":
                self.parallel = value if self.shared else 1
            elif key == "min_version":
                self.min_src = tuple(int(x) for x in value.split("."))
        try:
            if key != "password":
                save_settings({key: value})
        except OSError as e:
            self.event(f"could not save settings: {e}", "warn")
        label = SETTINGS_BY_KEY[key][1]
        shown = "(changed)" if key == "password" else (("Yes" if value else "No") if isinstance(value, bool) else value)
        was = "" if key == "password" else f" (was {('Yes' if old else 'No') if isinstance(old, bool) else old})"
        self.event(f"Setting changed ({source}): {label} = {shown}{was}")
        if key == "parallel" and not self.shared:
            self.event("Parallel Flashes only applies to the shared engine - the stock engine flashes one "
                       "board at a time", "warn")
        return True, ""

    def evict(self, key, force=False, source="cli", reason=None):
        """Manually drop a (ghost) entry. It stays ignored until it leaves the network and comes back."""
        with self.lock:
            d = self.devices.get(key)
            if d is None:
                return False, "No Such Board"
            if d.state == FLASHING and not force:
                return False, "Board Is Flashing - Confirm to Stop the Flash and Evict It"
            d.evicted = True
            self.forced.discard(key)
            for j in d.jobs:
                if j.running:
                    j.signal(signal.SIGTERM)
            if key in self.queue:
                self.queue.remove(key)
            self._clear_processes(d)
            self._finished(d)
            del self.devices[key]
            self.ignored[key] = 0
            if reason:
                self.dev_event(d, reason, "unplug")
            else:
                self.dev_event(d, f"evicted manually ({source}, was {state_label(d.state)}) - ignored until "
                                  f"it leaves the network and comes back", "warn")
            return True, ""

    def _flash_exit(self, d, job):
        with self.lock:
            if self.stop.is_set() or getattr(d, "evicted", False):
                return
            mins = (time.time() - (d.flash_start or time.time())) / 60
            if d.state == UNPLUGGED:
                self.dev_event(d, f"flash process ended ({job.status()}) after the board was unplugged", "error")
                return
            if job.returncode == 0:
                d.state, d.note = VERIFYING, "flashed - waiting for reboot into new firmware"
                d.flash_end = time.time()
                d.went_offline = False
                d.verify_deadline = d.flash_end + self.a.verify_timeout
                d.next_check = d.flash_end + 15
                self.dev_event(d, f"flash finished in {mins:.1f} min - verifying after reboot (don't unplug yet)")
                if d.flash_active_s:
                    avg = d.flash_bytes * 8 / d.flash_active_s
                    link = self.netmon.speed or 1000
                    self.dev_event(d, f"image transfer: {d.flash_bytes / 1e6:.0f} MB, average {fmt_rate(avg)}, "
                                   f"peak {fmt_rate(d.peak_bps)} ({avg / (link * 1e6):.0%} of the "
                                   f"{link} Mb/s link)")
            else:
                why = getattr(d, "stall_why", None)
                d.stall_why = None
                last = [ln for ln in job.buf.snapshot()[-12:] if ln.strip() and not ln.startswith("[process")]
                self._retry_or_fail(d, why or f"flash failed ({job.status()}): "
                                              f"{last[-1].strip()[:120] if last else '?'}")

    # ---------------------------------------------------------------- scanning
    def scan_once(self):
        found, err = arp_scan(self.a.subnet)
        if err != self.scan_error:
            if err:
                self.event(err, "error")
            self.scan_error = err
        found = {ip: mac for ip, mac in found.items() if ip not in self.exclude}
        now = time.time()
        with self.lock:
            seen = set()
            for ip, mac in found.items():
                key = mac or ip
                o = self.others.get(key)
                allowed = mac_allowed(mac, self.a.mac_prefixes) or key in self.vouched
                if not allowed or (o and o["sticky"]):
                    d = self.devices.get(key)
                    if d is not None and d.state not in STICKY:      # filter changed while it was listed
                        del self.devices[key]
                        d = None
                    if d is None:
                        if o is None:
                            vendor = mac_vendor(mac)
                            o = self.others[key] = {"ip": ip, "mac": mac, "vendor": vendor, "sticky": False,
                                                    "reason": f"MAC Vendor {vendor or 'Unknown'} - Not SiMa.ai"}
                            if vendor:
                                self.event(f"{ip} ({mac}): Not a Modalix ({vendor}) - Ignored", "info")
                            else:
                                o["reason"] = "MAC Vendor Unknown - Checking Over SSH..."
                        o["ip"], o["seen"] = ip, now
                        # a MAC no vendor owns may be a Modalix with a mis-programmed MAC: look over SSH
                        if not o["vendor"] and not o["sticky"] and now >= o.get("next_vouch", 0):
                            o["next_vouch"] = now + 3600
                            self.pool.submit(self._vouch, key, ip, mac)
                        continue
                if o is not None and not o["sticky"]:
                    del self.others[key]                         # the filter now lets it through
                self.online[key] = (ip, now)
                if key in self.ignored:          # evicted: skip while it is still answering
                    self.ignored[key] = 0
                    continue
                seen.add(key)
                d = self.devices.get(key)
                if d is not None and d.state == UNPLUGGED:
                    del self.devices[key]
                    d = None
                if d is None:
                    for k, other in list(self.devices.items()):
                        if other.ip == ip and k != key and other.state not in STICKY:
                            del self.devices[k]
                    d = Device(key, ip, mac)
                    d.retrying = key in self.interrupted or key in self.attempts
                    self.devices[key] = d
                    self.dev_event(d, "PLUGGED IN - new board detected, checking firmware...", "plug")
                elif d.ip != ip:
                    self.dev_event(d, f"IP changed to {ip}")
                    d.ip = ip
                if d.missing_scans and d.state == VERIFYING:
                    d.went_offline = True
                d.missing_scans = 0
                d.last_seen = now

            for key, o in list(self.others.items()):
                if now - o["seen"] > max(30, self.a.interval * self.a.missing_scans * 2):
                    del self.others[key]                         # gone: check it again if it comes back

            for key in list(self.ignored):
                if key not in {(mac or ip) for ip, mac in found.items()}:
                    self.ignored[key] += 1
                    if self.ignored[key] >= self.a.missing_scans:
                        del self.ignored[key]   # gone for real: detect normally when it comes back

            for key, d in list(self.devices.items()):
                if key in seen:
                    continue
                if d.state == UNPLUGGED:
                    if now - d.gone_at > self.a.keep_unplugged:
                        del self.devices[key]
                    continue
                d.missing_scans += 1
                if self.in_grace(d):
                    # A reboot takes the board off the network for ~30-90 s (U-Boot answers ARP while it
                    # TFTP-boots), so a short absence is normal; a long one means it was unplugged.
                    if d.state == VERIFYING:
                        d.went_offline = True
                    if now - d.last_seen > self.a.missing_timeout:
                        self._mark_unplugged(d, now, during_flash=d.state == FLASHING)
                    continue
                if d.state == QUEUED and d.missing_scans >= self.a.missing_scans:
                    if key in self.queue:
                        self.queue.remove(key)
                if d.missing_scans >= self.a.missing_scans:
                    self._mark_unplugged(d, now)

            for key in seen:
                d = self.devices.get(key)
                if d is None:
                    continue
                if (self.a.done_evict > 0 and d.state in (DONE, UP_TO_DATE) and d.done_at
                        and now - d.done_at >= self.a.done_evict):
                    self.evict(key, source="auto", reason=(
                        f"auto-evicted {self.a.done_evict} s after completion (firmware {d.version_raw}) - "
                        f"ignored until it is unplugged and plugged back in"))
                    continue
                if (d.state == FLASHING and d.progress is not None and self.a.stall_timeout > 0
                        and not getattr(d, "stall_why", None)
                        and d.progress.stalled_for() > self.a.stall_timeout):
                    job = next((j for j in reversed(d.jobs) if j.running), None)
                    if job:
                        idle = int(d.progress.stalled_for())
                        idle = f"{idle // 60} min {idle % 60} s" if idle >= 60 else f"{idle} s"
                        d.stall_why = (f"flash stalled in {d.progress.label()} - no progress for "
                                       f"{idle} (board reset mid-flash, or "
                                       f"a dead SSH session?)")
                        self.dev_event(d, d.stall_why + " - stopping it and retrying", "warn")
                        job.signal(signal.SIGTERM)
                        threading.Timer(15, lambda j=job: j.running and j.signal(signal.SIGKILL)).start()
                if d.state == VERIFYING:
                    if now > d.verify_deadline:
                        self._retry_or_fail(d, f"not back on {self.a.target} after "
                                               f"{self.a.verify_timeout // 60} min")
                    elif now >= d.next_check:
                        d.next_check = now + 3600            # the probe sets the next check
                        self.pool.submit(self._probe, d)
                elif d.state == BOOTING and d.retrying and d.retry_deadline and now > d.retry_deadline:
                    self.attempts[key] = self.a.retries        # unreachable: more retries cannot help
                    self._retry_or_fail(d, "not reachable over SSH - power-cycle the board")
                elif d.state in (BOOTING, LOGIN_FAILED) and now >= d.next_check:
                    d.next_check = now + 3600
                    self.pool.submit(self._probe, d)
                if d.state == FLASHING and d.jobs:
                    d.note = d.jobs[-1].buf.last_line()[:200] or "running..."

            # flashing rows: keep the live note fresh even while the board is offline
            for d in self.devices.values():
                if d.state == FLASHING and d.jobs:
                    d.note = d.jobs[-1].buf.last_line()[:200] or "running..."

    def _clear_processes(self, d):
        """Hide a board's processes from the web UI (they stay in the terminal UI and in the log files)."""
        hidden = [j for j in d.jobs if not getattr(j, "web_hidden", False)]
        for j in hidden:
            j.web_hidden = True
        if hidden:
            self.event(f"{d.ip}: cleared {len(hidden)} process{'es' if len(hidden) > 1 else ''} from the web view "
                       f"(log kept: {os.path.basename(hidden[-1].logpath)})")

    def _mark_unplugged(self, d, now, during_flash=False):
        prev = d.state
        self._clear_processes(d)
        d.state, d.gone_at = UNPLUGGED, now
        if prev == VERIFYING:
            self.interrupted.add(d.key)
            d.note = "unplugged before verification (eMMC was already written)"
            self.dev_event(d, f"UNPLUGGED before the new firmware could be verified (gone for "
                              f"{int(now - d.last_seen)} s). The flash itself finished - plug it back in "
                              f"to confirm it boots {self.a.target}.", "warn")
            return
        if during_flash:
            d.note = "unplugged DURING FLASH - board may need recovery"
            for j in d.jobs:
                j.signal(signal.SIGTERM)
            self.failed_keys.add(d.key)
            self.interrupted.add(d.key)
            self.dev_event(d, f"UNPLUGGED during flash (gone for {int(now - d.last_seen)} s)! The flash was aborted - "
                              f"it is retried automatically as soon as the board is back (power-cycle it if needed).",
                           "error")
        else:
            d.note = f"unplugged (was: {prev}{', ' + d.version_raw if d.version_raw else ''})"
            level = "unplug" if prev in (DONE, UP_TO_DATE) else "warn"
            extra = "" if prev in (DONE, UP_TO_DATE, NOT_SIMA) else " before it was updated"
            if prev in (DONE, UP_TO_DATE):
                # Successful board taken away: nothing left to show, drop its row.
                self.dev_event(d, f"UNPLUGGED - firmware {d.version_raw or '?'} OK, removed from list", level)
                self.devices.pop(d.key, None)
            else:
                self.dev_event(d, f"UNPLUGGED{extra} (last state: {prev})", level)

    def net_loop(self):
        nm = self.netmon
        if nm.iface:
            self.event(f"Network: host interface {nm.iface} on {self.a.subnet}, link "
                       f"{nm.speed or '?'} Mb/s {nm.duplex or ''}".rstrip())
            if nm.speed and nm.speed < 1000:
                self.event(f"Host interface {nm.iface} negotiated only {nm.speed} Mb/s - not gigabit", "warn")
        else:
            self.event(f"Network: no host interface found on {self.a.subnet} - bandwidth not measured", "warn")
        while not self.stop.is_set():
            try:
                nm.sample()
                with self.lock:
                    by_ip = {d.ip: d for d in self.devices.values()}
                    for d in by_ip.values():
                        d.tx_bps = 0.0
                    for ip, r in nm.peers.items():
                        d = by_ip.get(ip)
                        if d is None:
                            continue
                        d.tx_bps = r["tx_bps"]
                        if d.state == FLASHING:
                            d.peak_bps = max(d.peak_bps, d.tx_bps)
                            if d.tx_bps > 1e6:
                                d.flash_bytes += d.tx_bps / 8
                                d.flash_active_s += 1
                    for d in self.devices.values():          # flash progress, once a second
                        if d.progress is None:
                            continue
                        if d.state == FLASHING and d.jobs:
                            d.progress.feed(d.jobs[-1])
                        elif d.state == VERIFYING and d.flash_end:
                            d.progress.verifying(time.time() - d.flash_end)
                # pre-measure the shared engine's eMMC image as soon as the TFTP server has it
                if self.shared and os.path.exists(self.assets_path) and not getattr(self, "_sized", False):
                    try:
                        with open(self.assets_path) as f:
                            for pth in json.load(f).get("emmc", []):
                                self.sizer.get(pth)
                        self._sized = True
                    except (OSError, ValueError):
                        pass
            except Exception as e:  # noqa: BLE001
                self.event(f"network monitor error: {type(e).__name__}: {e}", "error")
            self.stop.wait(1)

    def scanner(self):
        self.event(f"Scanning {self.a.subnet} every {self.a.interval:g}s (ignoring "
                   f"{', '.join(sorted(self.exclude))}). Target {self.a.target}, "
                   f"engine={self.a.engine}, parallel={self.parallel}"
                   + (", DRY RUN" if self.a.dry_run else ""))
        while not self.stop.is_set():
            t0 = time.time()
            try:
                self.scan_once()
                self.dispatch()
            except Exception as e:  # noqa: BLE001
                self.event(f"scanner error: {type(e).__name__}: {e}", "error")
            self.stop.wait(max(0.5, self.a.interval - (time.time() - t0)))

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        self.start_server()
        threading.Thread(target=self.scanner, daemon=True).start()
        threading.Thread(target=self.net_loop, daemon=True).start()

    def flashing(self):
        with self.lock:
            return [d for d in self.devices.values() if d.state == FLASHING]

    # ---------------------------------------------------------------- connect (SSH)
    def connectable(self):
        """Upgraded cards that are on the network right now, also when their row was already cleared."""
        now, limit = time.time(), max(10, 3 * self.a.interval)
        with self.lock:
            known = {r["mac"]: r["to_version"] for r in self.history.rows if r["mac"]}
            known.update(self.upgraded)
            out = []
            for key, (ip, seen) in self.online.items():
                d = self.devices.get(key)
                if key in known and now - seen <= limit and (d is None or d.state in (DONE, UP_TO_DATE)):
                    out.append({"key": key, "ip": ip, "mac": key if ":" in key else "", "firmware": known[key]})
        return sorted(out, key=lambda c: ipaddress.ip_address(c["ip"]))

    def connect(self, key, source="web"):
        """Open (or return the already open) SSH session to an upgraded card; returns (job id or None, message)."""
        with self.lock:
            card = next((c for c in self.connectable() if c["key"] == key), None)
            if card is None:
                return None, "This Card Is Not Online or Not Upgraded"
            for j in self.jobs:
                if getattr(j, "ssh_key", None) == key and j.running:
                    return j.id, ""
            if sum(1 for j in self.jobs if getattr(j, "ssh_key", None) and j.running) >= 20:
                return None, "Too Many Open SSH Sessions (20) - Close One First"

            def ended(job):
                if job.returncode == 0 or job.ended - job.started > 15:
                    job.web_hidden = True                     # normal end; a failed login stays visible
                self.event(f"SSH session to {card['ip']} ended")
            try:
                job = self.new_job(f"SSH {card['ip']}", ssh_shell_cmd(card["ip"], self.a.user),
                                   f"ssh-{card['ip']}-{dt.datetime.now().strftime('%H%M%S')}.log",
                                   on_exit=ended, env={"SSHPASS": self.a.password, "TERM": "xterm-256color",
                                                       "COLORTERM": "truecolor", "NO_COLOR": ""})
            except OSError as e:
                return None, f"Could Not Start SSH: {e}"
            job.ssh_key = key
            self.event(f"SSH session to {card['ip']} opened ({source})")
            return job.id, ""

    def restart_blockers(self):
        with self.lock:
            return [d for d in self.devices.values() if d.state in (FLASHING, VERIFYING)]

    def request_restart(self, source="cli"):
        """Restart the whole program once no board is flashing / verifying; asking again cancels."""
        with self.lock:
            if self.restart_pending:
                self.restart_pending = False
                self.event(f"dashboard restart cancelled ({source})")
                return True, "Restart Cancelled"
            for path in (SCRIPT, os.path.join(SCRIPT_DIR, "webui.py")):     # never restart into a broken file
                try:
                    with open(path, encoding="utf-8") as f:
                        compile(f.read(), path, "exec")
                except (OSError, SyntaxError, ValueError) as e:
                    self.event(f"dashboard restart refused: {os.path.basename(path)}: {e}", "error")
                    return False, f"Not Restarted - Problem in {os.path.basename(path)}: {e}"
            self.restart_pending = True
            n = len(self.restart_blockers())
            msg = (f"Restarting After {n} Busy Board{'s' if n > 1 else ''} Finish{'' if n > 1 else 'es'} "
                   f"(No New Flashes Start Until Then)" if n else "Restarting...")
            self.event(f"dashboard restart requested ({source}): {msg}")
            return True, msg

    def restart_due(self):
        with self.lock:
            if self.restart_pending and not self.restart_blockers():
                self.restarting = True
            return self.restarting

    def shutdown(self):
        self.stop.set()
        busy = self.flashing()
        running = [j for j in self.jobs if j.running]
        for j in running:
            j.signal(signal.SIGTERM)
        t_end = time.time() + 8
        while time.time() < t_end and any(j.running for j in running):
            time.sleep(0.2)
        for j in running:
            j.signal(signal.SIGKILL)
        self.pool.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(self.state_dir, ignore_errors=True)
        return busy

    def rows(self):
        with self.lock:
            return sorted(self.devices.values(), key=lambda d: d.first_seen)


    def counts(self):
        with self.lock:
            c = collections.Counter(d.state for d in self.devices.values())
        online = sum(v for k, v in c.items() if k != UNPLUGGED)
        return online, c

    # ---------------------------------------------------------------- web API helpers
    @staticmethod
    def elapsed(d, now=None):
        now = now or time.time()
        if d.state == UNPLUGGED:
            return int(now - d.gone_at)
        t0 = d.flash_start if d.state in (FLASHING, VERIFYING) and d.flash_start else d.first_seen
        return int(now - t0)

    def job_info(self, j):
        return {"id": j.id, "name": j.name, "status": j.status(), "status_label": j.status_label(),
                "running": j.running,
                "started": j.started, "duration": int((j.ended or time.time()) - j.started),
                "log": os.path.basename(j.logpath), "server": j is self.server_job,
                "ssh": bool(getattr(j, "ssh_key", None))}

    def snapshot(self, since_event=0):
        """Everything the web dashboard needs, as plain JSON-able data."""
        online, c = self.counts()
        now = time.time()
        with self.lock:
            devices = [{
                "key": d.key, "ip": d.ip, "mac": d.mac, "state": d.state, "state_label": self.label_of(d),
                "can_retry": d.state == FAILED,
                "can_reflash": d.state in self.REFLASHABLE and not self.a.dry_run,
                "firmware": d.version_raw, "model": d.model, "note": self.note_label(d),
                "elapsed": self.elapsed(d, now),
                "tx_bps": d.tx_bps, "peak_bps": d.peak_bps,
                "progress": self.progress_of(d)[0], "phase": self.progress_of(d)[1], "eta": self.eta_of(d),
                "link": d.link[1] if d.link else None, "link_iface": d.link[0] if d.link else None,
                "job": d.jobs[-1].id if d.jobs and not getattr(d.jobs[-1], "web_hidden", False) else None,
            } for d in self.rows()]
            jobs = [self.job_info(j) for j in self.jobs if not getattr(j, "web_hidden", False)]
            others = sorted(({"ip": o["ip"], "mac": o["mac"], "vendor": o["vendor"], "reason": o["reason"]}
                             for o in self.others.values()), key=lambda o: tuple(map(int, o["ip"].split("."))))
        with self.events_lock:
            evs = list(self.events)
            first = self.events_version - len(evs)
        start = max(since_event, first, self.events_version - 300)
        events = [{"seq": first + i, "ts": ts, "msg": msg, "level": lvl}
                  for i, (ts, msg, lvl) in enumerate(evs) if first + i >= start]
        return {
            "target": self.a.target, "subnet": self.a.subnet, "engine": self.a.engine,
            "parallel": self.parallel, "dry_run": self.a.dry_run, "tftp": self.server_state(),
            "tftp_label": self.server_label(), "engine_label": title_case(self.a.engine),
            "boot_id": self.boot_id, "restart_pending": self.restart_pending,
            "connectable": self.connectable(), "ssh_user": self.a.user,
            "history_n": len(self.history.rows), "logs_dir": self.logs_dir, "interval": self.a.interval,
            "counts": {"online": online, "flashing": c[FLASHING], "queued": c[QUEUED] + sum(1 for d in self.devices.values() if d.retrying and d.state in (BOOTING, CHECKING)),
                       "verifying": c[VERIFYING], "uptodate": c[UP_TO_DATE] + c[DONE],
                       "completed": self.completed, "failed": self.failed},
            "config": {"retries": self.a.retries, "grace": self.a.missing_timeout, "done_evict": self.a.done_evict,
                       "user": self.a.user, "verify_timeout": self.a.verify_timeout},
            "devices": devices, "jobs": jobs, "others": others, "mac_prefixes": self.a.mac_prefixes, "events": events, "event_seq": self.events_version,
            "net": self.netmon.info(),
            "server_job": self.server_job.id if self.server_job else None,
            "can_restart_server": bool(self.shared and not self.a.dry_run
                                       and not (self.server_job and self.server_job.running)),
        }

    def get_job(self, job_id):
        # no lock: keystrokes and terminal output must never wait for a scan (appends to the list are atomic)
        return next((j for j in self.jobs if j.id == job_id and not getattr(j, "web_hidden", False)), None)


# =========================================================================== logo

# 6-row bitmap font for the "SiMa NEAT" splash logo ('#' = lit pixel).
GLYPHS = {
    "S": [" ####", "#    ", " ### ", "    #", "    #", "#### "],
    "i": ["#", " ", "#", "#", "#", "#"],
    "M": ["#   #", "## ##", "# # #", "#   #", "#   #", "#   #"],
    "a": ["    ", " ## ", "   #", " ###", "#  #", " ###"],
    "N": ["#   #", "##  #", "# # #", "#  ##", "#   #", "#   #"],
    "E": ["####", "#   ", "### ", "#   ", "#   ", "####"],
    "A": [" ## ", "#  #", "#  #", "####", "#  #", "#  #"],
    "T": ["#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  "],
    " ": ["  ", "  ", "  ", "  ", "  ", "  "],
}
LOGO_TEXT = "SiMa NEAT"
# NEAT spectrum: #16c8a6 -> #4bb54a -> #a9c81c -> #3a86ec -> #f2801d
SPECTRUM_RGB = [(0x16, 0xc8, 0xa6), (0x4b, 0xb5, 0x4a), (0xa9, 0xc8, 0x1c), (0x3a, 0x86, 0xec), (0xf2, 0x80, 0x1d)]
LOGO_GRADIENT = [43, 71, 148, 33, 208]          # nearest xterm-256 colours


def spectrum_at(f):
    """Interpolated spectrum colour at position f in [0, 1]."""
    f = min(max(f, 0.0), 1.0) * (len(SPECTRUM_RGB) - 1)
    i = min(int(f), len(SPECTRUM_RGB) - 2)
    t = f - i
    a, b = SPECTRUM_RGB[i], SPECTRUM_RGB[i + 1]
    return tuple(round(a[k] + (b[k] - a[k]) * t) for k in range(3))


def logo_bitmap(text=LOGO_TEXT):
    rows = [""] * 6
    for i, ch in enumerate(text):
        g = GLYPHS[ch]
        for r in range(6):
            rows[r] += g[r] + (" " if i < len(text) - 1 else "")
    return rows


RESET, BOLD, DIM = "\x1b[0m", "\x1b[1m", "\x1b[2m"


def rgb(r, g, b):
    return f"\x1b[38;2;{r};{g};{b}m"


def spectrum_text(text):
    """Text coloured along the NEAT spectrum, one colour step per character."""
    n = max(1, len(text) - 1)
    return "".join(rgb(*spectrum_at(i / n)) + ch for i, ch in enumerate(text)) + RESET


def print_intro(args):
    """Coloured logo + run summary, printed in the plain terminal (before sudo / in web mode)."""
    if not sys.stdout.isatty():
        return
    teal, text2, text3 = SPECTRUM_RGB[0], (0xaa, 0xb6, 0xc4), (0x6c, 0x7a, 0x8a)
    mode = "Terminal + Web Dashboard" if args.mode == "both" else \
        "Web Dashboard" if args.mode == "web" else "Headless" if args.headless else "Terminal Dashboard"
    engine = (f"Shared TFTP, Up to {args.parallel} Boards in Parallel" if args.engine == "shared"
              else "Stock sima-cli, One Board at a Time")
    print("\n" + logo_ansi() + "\n")
    print("  " + spectrum_text("━" * 86))
    print(f"  {BOLD}ModaFleet{RESET} {rgb(*text2)}· Modalix Platform Manager{RESET}   {rgb(*text2)}2.1.x  →  {RESET}"
          f"{rgb(*teal)}{BOLD}{args.target}{RESET}" + (f"   {rgb(*SPECTRUM_RGB[4])}Dry Run{RESET}" if args.dry_run else ""))
    rows = [("Subnet", f"{args.subnet}  (Scan Every {args.interval:g}s)"), ("Engine", engine), ("Mode", mode)]
    if args.mode in ("web", "both"):
        rows.append(("Web", f"http://{'localhost' if args.web_host in ('0.0.0.0', '127.0.0.1') else args.web_host}"
                            f":{args.web_port}"))
    for k, v in rows:
        print(f"  {rgb(*text3)}{k:<8}{RESET}{rgb(*text2)}{v}{RESET}")
    print("  " + spectrum_text("━" * 86) + "\n", flush=True)


def logo_ansi(scale=2):
    """The logo as coloured ANSI text (for headless mode)."""
    rows = logo_bitmap()
    width = len(rows[0])
    out = []
    for row in rows:
        line = ""
        for x, px in enumerate(row):
            r, g, b = spectrum_at(x / max(1, width - 1))
            line += (f"\x1b[38;2;{r};{g};{b}m" + "█" * scale) if px == "#" else " " * scale
        out.append("  " + line + "\x1b[0m")
    return "\n".join(out)


# =========================================================================== TUI

STATE_STYLE = {
    DONE: ("green", True), UP_TO_DATE: ("green", False), FLASHING: ("yellow", True),
    VERIFYING: ("cyan", True), QUEUED: ("cyan", False), FAILED: ("red", True),
    TOO_OLD: ("magenta", False), LOGIN_FAILED: ("magenta", False), IN_NETBOOT: ("red", False),
    UNPLUGGED: ("dim", False), NOT_SIMA: ("dim", False),
}
EVENT_STYLE = {"done": ("green", True), "error": ("red", True), "warn": ("yellow", False),
               "flash": ("yellow", True), "plug": ("cyan", True), "unplug": ("blue", True)}


class TUI:
    def __init__(self, mgr):
        self.m = mgr
        self.view = "dash"
        self.sel = 0
        self.job = None
        self.scroll = 0
        self.last_ctrl_c = 0
        self.flash_msg = None
        self.seen_events = 0
        self.confirm_evict = None        # (key, deadline)
        self.card_sel = 0                # connect view: selected card
        self.set_sel = 0                 # settings view: selected row
        self.editing = None              # settings view: text being typed, or None

    def color(self, name, bold=False):
        if name == "dim":
            return curses.A_DIM
        attr = curses.color_pair(self.pairs.get(name, 0))
        return attr | (curses.A_BOLD if bold else 0)

    def put(self, y, x, text, attr=0):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        text = text.replace("\n", " ")[: max(0, w - x - (1 if y == h - 1 else 0))]
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass

    TABS = [("dash", "Boards"), ("job", "Processes"), ("connect", "Connect"), ("completed", "Completed"),
            ("events", "Events"), ("settings", "Settings")]

    def go_tab(self, i):
        view = self.TABS[i % len(self.TABS)][0]
        if view == "job":
            jobs = self.all_jobs()
            if not jobs:
                self.flash_msg = ("No Process Yet - They Start With the TFTP Server and With Each Flash.", time.time() + 4)
                return
            self.open_job(self.job if self.job in jobs else next((j for j in reversed(jobs) if j.running), jobs[-1]))
            return
        self.view, self.editing = view, None
        if view in ("events", "completed"):
            self.scroll = 0

    def draw_tabs(self):
        w = self.root.getmaxyx()[1]
        m, x = self.m, 1
        count = {"dash": len(m.devices), "job": sum(1 for j in self.all_jobs() if j.running),
                 "connect": len(m.connectable()), "completed": len(m.history.rows)}
        self.root.erase()
        for i, (view, name) in enumerate(self.TABS):
            text = f" {i + 1} {name}{f' ({count[view]})' if count.get(view) else ''} "
            if x + len(text) >= w:
                break
            on = view == self.view
            self.root.addstr(0, x, text, (self.color("green", True) | curses.A_REVERSE) if on else curses.A_BOLD)
            x += len(text) + 1
        self.root.noutrefresh()

    def main(self, scr):
        self.root = self.scr = scr           # row 0: tab bar; self.scr: the window below it
        curses.curs_set(0)
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        self.pairs = {}
        for i, (name, c) in enumerate([("red", curses.COLOR_RED), ("green", curses.COLOR_GREEN),
                                       ("yellow", curses.COLOR_YELLOW), ("blue", curses.COLOR_BLUE),
                                       ("magenta", curses.COLOR_MAGENTA), ("cyan", curses.COLOR_CYAN)], 1):
            curses.init_pair(i, c, bg)
            self.pairs[name] = i
        curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_CYAN)
        self.pairs["bar"] = 7
        curses.init_pair(8, curses.COLOR_MAGENTA, curses.COLOR_CYAN)
        self.pairs["bar2"] = 8
        # logo gradient (256-colour terminals), else cyan for "SiMa" and magenta for "NEAT"
        self.grad = []
        if curses.COLORS >= 256 and curses.COLOR_PAIRS > 40:
            for i, c in enumerate(LOGO_GRADIENT):
                curses.init_pair(20 + i, c, bg)
                self.grad.append(curses.color_pair(20 + i) | curses.A_BOLD)
        scr.keypad(True)
        scr.timeout(250)
        self.resize()
        self.m.start()                       # scanning + TFTP start behind the splash
        self.splash()
        while True:
            try:
                if self.m.restart_due():
                    return
                self.draw()
                k = self.scr.getch()
                if k == -1:
                    continue
                if k == curses.KEY_RESIZE:
                    self.resize()
                    continue
                self.key(k)
            except KeyboardInterrupt:
                busy = self.m.flashing()
                if busy and time.time() - self.last_ctrl_c > 5:
                    self.last_ctrl_c = time.time()
                    self.flash_msg = (f"{len(busy)} Board(s) Are Flashing - Press Ctrl+C Again Within 5 s "
                                      f"to Really Quit (They May Be Left in NetBoot)", time.time() + 5)
                    curses.beep()
                    continue
                return

    def resize(self):
        h, w = self.root.getmaxyx()
        self.root.clear()
        self.root.noutrefresh()
        self.scr = curses.newwin(max(1, h - 1), w, min(1, h - 1), 0)
        self.scr.keypad(True)
        self.scr.timeout(250)
        h, w = self.scr.getmaxyx()
        self.m.pty_size = (max(h - 2, 5), max(w, 20))
        for j in list(self.m.jobs):
            if j.running:
                j.set_size(*self.m.pty_size)
        self.scr.clear()

    def all_jobs(self):
        return list(self.m.jobs)

    # ---------------------------------------------------------------- splash
    def draw_logo(self, y0, x0, scale, reveal=1.0):
        rows = logo_bitmap()
        width = len(rows[0])
        split = len(logo_bitmap("SiMa ")[0])      # where "NEAT" starts (8-colour fallback)
        for r, row in enumerate(rows):
            for x, px in enumerate(row):
                if px != "#" or x > width * reveal:
                    continue
                if self.grad:
                    attr = self.grad[min(len(self.grad) - 1, x * len(self.grad) // width)]
                else:
                    attr = self.color("cyan" if x < split else "magenta", True)
                self.put(y0 + r, x0 + x * scale, "█" * scale, attr)

    def splash(self, seconds=3.0):
        m = self.m
        t0 = time.time()
        self.scr.timeout(40)
        try:
            while True:
                h, w = self.scr.getmaxyx()
                lw = len(logo_bitmap()[0])
                scale = 2 if w >= lw * 2 + 4 else 1
                el = time.time() - t0
                self.scr.erase()
                if w >= lw * scale and h >= 14:
                    y0 = max(0, (h - 14) // 2)
                    self.draw_logo(y0, (w - lw * scale) // 2, scale, reveal=min(1.0, el / 0.8))
                    y = y0 + 8
                else:
                    y = max(0, h // 2 - 3)
                    self.put(y, max(0, (w - 9) // 2), "SiMa", self.color("cyan", True))
                    self.put(y, max(0, (w - 9) // 2) + 5, "NEAT", self.color("magenta", True))
                    y += 2
                lines = [
                    (f"ModaFleet  ·  Modalix Platform Manager   2.1.x  ->  {m.a.target}", curses.A_BOLD),
                    (f"Subnet {m.a.subnet}   |   Engine {title_case(m.a.engine)} x{m.parallel}"
                     + ("   |   Dry Run" if m.a.dry_run else ""), 0),
                    (f"Web Dashboard: {m.web_url}" if m.web_url else "", self.color("green", True)),
                    ("Starting Network Scan" + (" and TFTP Server" if m.server_job else "")
                     + "." * (1 + int(el * 3) % 3), self.color("cyan")),
                    ("Press Any Key to Continue", curses.A_DIM),
                ]
                for i, (text, attr) in enumerate(lines):
                    self.put(y + i + (1 if i == 4 else 0), max(0, (w - len(text)) // 2), text, attr)
                self.scr.noutrefresh()
                curses.doupdate()
                k = self.scr.getch()
                if (k != -1 and k != curses.KEY_RESIZE) or el >= seconds:
                    break
        finally:
            self.scr.timeout(250)
            self.scr.erase()

    # ---------------------------------------------------------------- input
    def key(self, k):
        if self.view != "job" and self.editing is None:          # job view: keys belong to the process
            if ord("1") <= k <= ord("6"):
                self.go_tab(k - ord("1"))
                return
            if k in (curses.KEY_LEFT, curses.KEY_RIGHT) and self.view != "settings":
                cur = [v for v, _ in self.TABS].index(self.view)
                self.go_tab(cur + (1 if k == curses.KEY_RIGHT else -1))
                return
        if self.view == "dash":
            rows = self.m.rows()
            if k in (curses.KEY_UP, ord("k")):
                self.sel = max(0, self.sel - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                self.sel = min(max(0, len(rows) - 1), self.sel + 1)
            elif k in (10, 13, curses.KEY_ENTER):
                if rows and self.sel < len(rows) and rows[self.sel].jobs:
                    self.open_job(rows[self.sel].jobs[-1])
                else:
                    self.flash_msg = ("No Process for This Board Yet (It Is Only Started When Flashing).",
                                      time.time() + 4)
            elif k in (ord("s"), ord("S")):
                self.view, self.editing = "settings", None
            elif k in (ord("t"), ord("T")):
                if self.m.server_job:
                    self.open_job(self.m.server_job)
                else:
                    self.flash_msg = ("No TFTP Server Process (Stock Engine or Dry Run).", time.time() + 4)
            elif k in (ord("e"), ord("E")):
                self.view, self.scroll = "events", 0
            elif k == 9:
                jobs = self.all_jobs()
                if jobs:
                    self.open_job(jobs[-1])
            elif k in (ord("x"), ord("X"), curses.KEY_DC):
                if not rows or self.sel >= len(rows):
                    return
                d = rows[self.sel]
                c = self.confirm_evict
                if c and c[0] == d.key and time.time() < c[1]:
                    self.confirm_evict = None
                    ok, msg = self.m.evict(d.key, force=True, source="terminal")
                    if not ok:
                        self.flash_msg = (msg, time.time() + 4)
                else:
                    self.confirm_evict = (d.key, time.time() + 5)
                    what = (f"{d.ip} Is FLASHING - Press X Again Within 5 s to Stop Its Flash and Evict It"
                            if d.state == FLASHING else
                            f"Press X Again Within 5 s to Evict {d.name()} (Ignored Until It Leaves and Comes Back)")
                    self.flash_msg = (what, time.time() + 5)
            elif k in (ord("w"), ord("W")):
                if rows and self.sel < len(rows):
                    self.ask_reflash(rows[self.sel].key, rows[self.sel].name())
            elif k in (ord("o"), ord("O")):
                cards = self.m.connectable()
                cur = rows[self.sel].key if rows and self.sel < len(rows) else None
                self.card_sel = next((i for i, c in enumerate(cards) if c["key"] == cur), 0)
                self.view = "connect"
            elif k in (ord("c"), ord("C")):
                self.view, self.scroll = "completed", 0
            elif k in (ord("f"), ord("F")):
                if rows and self.sel < len(rows):
                    ok, msg = self.m.retry(rows[self.sel].key, "terminal")
                    if not ok:
                        self.flash_msg = (msg, time.time() + 4)
            elif k in (ord("r"), ord("R")):
                if self.m.shared and not self.m.a.dry_run and not (self.m.server_job and self.m.server_job.running):
                    self.m.start_server()
                    self.flash_msg = ("The TFTP Server Was Stopped - Restarting It (Press R Again to Restart the "
                                      "Dashboard)", time.time() + 6)
                else:
                    self.flash_msg = (self.m.request_restart("terminal")[1], time.time() + 6)
        elif self.view == "job":
            if k == 27:
                self.view = "dash"
            elif k == 9:
                jobs = self.all_jobs()
                if jobs:
                    i = jobs.index(self.job) if self.job in jobs else -1
                    self.open_job(jobs[(i + 1) % len(jobs)])
            elif k == curses.KEY_PPAGE:
                self.scroll += self.scr.getmaxyx()[0] - 3
            elif k == curses.KEY_NPAGE:
                self.scroll = max(0, self.scroll - (self.scr.getmaxyx()[0] - 3))
            elif k == curses.KEY_HOME:
                self.scroll = 10 ** 9
            elif k == curses.KEY_END:
                self.scroll = 0
            elif k in (10, 13, curses.KEY_ENTER):
                self.job.send(b"\r")
            elif k in (curses.KEY_BACKSPACE, 127, 8):
                self.job.send(b"\x7f")
            elif 32 <= k < 127:
                self.job.send(bytes([k]))
        elif self.view == "settings":
            self.settings_key(k)
        elif self.view == "connect":
            cards = self.m.connectable()
            if k in (27, ord("q"), ord("o"), ord("Q"), ord("O")):
                self.view = "dash"
            elif k == curses.KEY_DOWN:
                self.card_sel = min(max(0, len(cards) - 1), self.card_sel + 1)
            elif k == curses.KEY_UP:
                self.card_sel = max(0, self.card_sel - 1)
            elif k in (10, 13, curses.KEY_ENTER) and cards:
                self.ssh_shell(cards[min(self.card_sel, len(cards) - 1)])
            elif k in (ord("w"), ord("W")) and cards:
                c = cards[min(self.card_sel, len(cards) - 1)]
                self.ask_reflash(c["key"], f"{c['ip']} ({c['mac']})")
        elif self.view == "completed":
            page = self.scr.getmaxyx()[0] - 4
            if k in (27, ord("q"), ord("c"), ord("Q"), ord("C")):
                self.view = "dash"
            elif k in (curses.KEY_DOWN, curses.KEY_NPAGE):
                self.scroll += 1 if k == curses.KEY_DOWN else page
            elif k in (curses.KEY_UP, curses.KEY_PPAGE):
                self.scroll = max(0, self.scroll - (1 if k == curses.KEY_UP else page))
        elif self.view == "events":
            if k in (27, ord("q"), ord("e"), ord("Q"), ord("E")):
                self.view = "dash"
            elif k == curses.KEY_PPAGE:
                self.scroll += self.scr.getmaxyx()[0] - 3
            elif k == curses.KEY_NPAGE:
                self.scroll = max(0, self.scroll - (self.scr.getmaxyx()[0] - 3))
            elif k == curses.KEY_HOME:
                self.scroll = 10 ** 9
            elif k == curses.KEY_END:
                self.scroll = 0

    # ---------------------------------------------------------------- settings
    def settings_key(self, k):
        items = self.m.settings()["items"]
        self.set_sel = min(self.set_sel, len(items) - 1)
        it = items[self.set_sel]
        if self.editing is not None:                       # typing a value
            if k == 27:
                self.editing = None
            elif k in (10, 13, curses.KEY_ENTER):
                ok, msg = self.m.update_setting(it["key"], self.editing, "terminal")
                if ok:
                    self.editing = None
                else:
                    self.flash_msg = (msg, time.time() + 4)
            elif k in (curses.KEY_BACKSPACE, 127, 8):
                self.editing = self.editing[:-1]
            elif 32 <= k < 127 and len(self.editing) < 64:
                self.editing += chr(k)
            return
        if k in (27, ord("q"), ord("Q"), ord("s"), ord("S")):
            self.view = "dash"
        elif k in (curses.KEY_UP, ord("k")):
            self.set_sel = max(0, self.set_sel - 1)
        elif k in (curses.KEY_DOWN, ord("j")):
            self.set_sel = min(len(items) - 1, self.set_sel + 1)
        elif k in (10, 13, curses.KEY_ENTER, ord(" ")):
            if it["type"] == "bool":
                self.m.update_setting(it["key"], not it["value"], "terminal")
            else:
                self.editing = "" if it["type"] == "password" else str(it["value"])
        elif k in (curses.KEY_LEFT, curses.KEY_RIGHT, ord("-"), ord("+")):
            sign = 1 if k in (curses.KEY_RIGHT, ord("+")) else -1
            if it["type"] == "bool":
                self.m.update_setting(it["key"], not it["value"], "terminal")
            elif it["type"] in ("int", "float"):
                step = 0.5 if it["type"] == "float" else (1 if it["max"] <= 20 else 10)
                v = min(it["max"], max(it["min"], it["value"] + sign * step))
                if v != it["value"]:
                    self.m.update_setting(it["key"], v, "terminal")

    def draw_settings(self):
        h, w = self.scr.getmaxyx()
        data = self.m.settings()
        self.header(" Settings  |  Changes Apply Immediately and Are Saved to settings.json (Except the Password)")
        y = 2
        self.put(y, 2, f"{'Setting':<34}{'Value':<26}About", curses.A_BOLD | curses.A_UNDERLINE)
        y += 1
        for i, it in enumerate(data["items"]):
            v = it["value"]
            shown = ("Yes" if v else "No") if it["type"] == "bool" else str(v)
            if it["type"] in ("int", "float") and it["key"] == "done_evict" and v == 0:
                shown = "0 (Never)"
            sel = i == self.set_sel
            attr = curses.A_REVERSE if sel and self.editing is None else 0
            self.put(y, 0, (" " * w) if sel else "", attr)
            self.put(y, 2, f"{it['label']:<34}", attr | curses.A_BOLD)
            if sel and self.editing is not None:
                text = ("•" * len(self.editing) if it["type"] == "password" else self.editing) + "▌"
                self.put(y, 36, f"{text:<26}", self.color("green", True) | curses.A_UNDERLINE)
            else:
                val_attr = attr | (self.color("green" if v else "red", True) if it["type"] == "bool" else
                                   self.color("cyan", True))
                self.put(y, 36, f"{shown:<26}", val_attr)
            rng = f"  [{it['min']:g}-{it['max']:g}]" if it["type"] in ("int", "float") else ""
            self.put(y, 62, it["help"] + rng, attr | (0 if sel else curses.A_DIM))
            y += 1
        y += 1
        self.put(y, 2, "Fixed for This Run (Restart With Command-Line Flags to Change)", curses.A_BOLD)
        y += 1
        for f in data["fixed"]:
            self.put(y, 4, f"{f['label']:<32}", curses.A_DIM)
            self.put(y, 36, str(f["value"]))
            y += 1
        if self.editing is not None:
            self.footer(" Type a Value | Enter: Save | Backspace: Delete | Esc: Cancel")
        else:
            self.footer(" Up/Down: Select | Enter: Edit / Toggle | Left/Right: - / + | Esc: Back | Ctrl+C: Quit")

    def ask_reflash(self, key, name):
        """W twice within 5 s: force a reflash."""
        c = getattr(self, "confirm_reflash", None)
        if c and c[0] == key and time.time() < c[1]:
            self.confirm_reflash = None
            ok, msg = self.m.reflash(key, "terminal")
            self.flash_msg = ((f"Reflash of {name} Queued" if ok else msg), time.time() + 4)
            if ok:
                self.view = "dash"
        else:
            self.confirm_reflash = (key, time.time() + 5)
            self.flash_msg = (f"Press W Again Within 5 s to REFLASH {name} (Full NetBoot + Flash, ~10 Min)",
                              time.time() + 5)

    def open_job(self, job):
        self.job, self.view, self.scroll = job, "job", 0

    # ---------------------------------------------------------------- drawing
    def draw(self):
        self.draw_tabs()
        self.scr.erase()
        if self.view == "dash":
            self.draw_dash()
        elif self.view == "job":
            self.draw_job()
        elif self.view == "settings":
            self.draw_settings()
        elif self.view == "connect":
            self.draw_connect()
        elif self.view == "completed":
            self.draw_completed()
        else:
            self.draw_events()
        self.scr.noutrefresh()
        curses.doupdate()

    def header(self, text):
        h, w = self.scr.getmaxyx()
        self.put(0, 0, text.ljust(w), curses.color_pair(self.pairs["bar"]) | curses.A_BOLD)

    def footer(self, text):
        h, w = self.scr.getmaxyx()
        msg = self.flash_msg
        if msg and time.time() < msg[1]:
            self.put(h - 1, 0, msg[0].ljust(w), self.color("red", True) | curses.A_REVERSE)
        else:
            self.put(h - 1, 0, text.ljust(w), curses.color_pair(self.pairs["bar"]))

    def draw_dash(self):
        m = self.m
        h, w = self.scr.getmaxyx()
        online, c = m.counts()
        self.header(f" ModaFleet -> {m.a.target}  |  {m.a.subnet}  |  Engine "
                    f"{title_case(m.a.engine)} x{m.parallel}  |  TFTP: {m.server_label()}"
                    + ("  |  Dry Run" if m.a.dry_run else ""))
        self.put(1, 1, f"Online {online}   Flashing {c[FLASHING]}   Queued {c[QUEUED]}   Verifying "
                       f"{c[VERIFYING]}   Up to Date {c[UP_TO_DATE]}   |  This Session: Completed "
                       f"{m.completed}, Failed {m.failed}   |  "
                       + (f"Ignored Non-Modalix {len(m.others)}   |  " if m.others else "")
                       + (f"Web: {m.web_url}   |  " if m.web_url else "") + f"Logs: {m.logs_dir}", curses.A_BOLD)
        self.draw_net(2, w)
        cols = (f" {'#':>2}  {'IP':15} {'MAC':17} {'State':12} {'Progress':18} {'Firmware':22} {'Time':>6} "
                f"{'Net':>9} {'Link':>6}  Info")
        self.put(3, 0, cols.ljust(w), curses.A_UNDERLINE | curses.A_BOLD)
        rows = m.rows()
        self.sel = min(self.sel, max(0, len(rows) - 1))
        ev_h = max(6, (h - 6) // 3)
        max_rows = max(1, h - 6 - ev_h)
        start = max(0, self.sel - max_rows + 1)
        y = 4
        if not rows:
            self.put(y, 2, "No Boards Found Yet - Plug a Board Into the Network...", curses.A_DIM)
        now = time.time()
        for i, d in enumerate(rows[start:start + max_rows], start):
            t0 = d.flash_start if d.state in (FLASHING, VERIFYING) else d.first_seen
            el = int(now - t0) if d.state != UNPLUGGED else int(now - d.gone_at)
            tstr = f"{el // 60}:{el % 60:02d}"
            st_name, st_bold = STATE_STYLE.get(d.state, ("", False))
            attr = self.color(st_name, st_bold) if st_name else 0
            net = fmt_rate(d.tx_bps) if d.tx_bps >= 1e5 else "-"
            link = (f"{d.link[1] // 1000}G" if d.link[1] >= 1000 else f"{d.link[1]}M") if d.link else "-"
            pct, phase = m.progress_of(d)
            pre = f" {i + 1:>2}  {d.ip:15} {(d.mac or '-'):17} {m.label_of(d):12} "
            post = (f" {(d.version_raw or '-')[:22]:22} {tstr:>6} {net:>9} {link:>6}  "
                    + (f"{phase} · " if phase and d.state in (FLASHING, VERIFYING) else "")
                    + (f"ETA {fmt_eta(m.eta_of(d))} · " if m.eta_of(d) is not None and d.state != QUEUED else "")
                    + m.note_label(d))
            if i == self.sel:
                attr |= curses.A_REVERSE
                self.put(y, 0, " " * w, attr)
            self.put(y, 0, pre, attr)
            self.draw_progress(y, len(pre), pct, d.state, attr)
            self.put(y, len(pre) + 18, post, attr)
            y += 1
        # events
        ey = h - 1 - ev_h
        self.put(ey, 0, " Events ".ljust(w, "-"), curses.A_BOLD)
        evs = list(m.events)[-(ev_h - 1):]
        for i, (ts, msg, level) in enumerate(evs):
            name, bold = EVENT_STYLE.get(level, ("", False))
            self.put(ey + 1 + i, 1, f"{ts}  {msg}", self.color(name, bold) if name else 0)
        self.footer(f" Up/Down: Select | Enter: Open Process | R: {'Cancel Restart' if self.m.restart_pending else 'Restart Dashboard'} | "
                    "1-6 or Left/Right: Switch Tab | T: TFTP Server | X: Evict | F: Retry Failed | W: Reflash | Ctrl+C: Quit")

    def draw_progress(self, y, x, pct, state, attr=0):
        """12-cell bar in the NEAT spectrum + percentage (18 columns)."""
        if pct is None:
            self.put(y, x, f"{'-':<18}", attr)
            return
        cells = 12
        filled = int(pct / 100 * cells + 0.5)
        for i in range(cells):
            if i < filled:
                if state in (FAILED, UNPLUGGED):
                    a = self.color("red", True)
                elif self.grad:
                    a = self.grad[min(len(self.grad) - 1, i * len(self.grad) // cells)]
                else:
                    a = self.color("green", True)
                self.put(y, x + i, "█", a)
            else:
                self.put(y, x + i, "░", curses.A_DIM | (attr & curses.A_REVERSE))
        self.put(y, x + cells, f" {pct:3.0f}% ", attr | curses.A_BOLD)

    SPARK = " ▁▂▃▄▅▆▇█"

    def draw_net(self, y, w):
        """Network line: host link, TX rate, utilisation bar in the NEAT spectrum, history sparkline."""
        nm = self.m.netmon
        if not nm.iface:
            self.put(y, 1, "Network: No Host Interface on the Board Subnet", curses.A_DIM)
            return
        speed = nm.speed or 0
        util = nm.util()
        x = 1
        head = f"Network {nm.iface} {speed or '?'} Mb/s {title_case(nm.duplex or '')}".rstrip() + "  |  TX "
        self.put(y, x, head, curses.A_BOLD)
        x += len(head)
        rate = f"{fmt_rate(nm.tx_bps):>10} "
        self.put(y, x, rate, self.color("green", True) if util >= 0.7 else curses.A_BOLD)
        x += len(rate)
        bar_w = 24
        filled = int(round(min(util, 1.0) * bar_w))
        self.put(y, x, "[", curses.A_DIM)
        for i in range(bar_w):
            if i < filled:
                attr = self.grad[min(len(self.grad) - 1, i * len(self.grad) // bar_w)] if self.grad \
                    else self.color("cyan", True)
                self.put(y, x + 1 + i, "█", attr)
            else:
                self.put(y, x + 1 + i, "·", curses.A_DIM)
        self.put(y, x + 1 + bar_w, "]", curses.A_DIM)
        x += bar_w + 2
        tail = f" {util:4.0%} of Link  |  RX {fmt_rate(nm.rx_bps)}  |  Peak {fmt_rate(nm.peak_bps)}  |  "
        self.put(y, x, tail, curses.A_BOLD)
        x += len(tail)
        hist = list(nm.history)[-max(0, w - x - 2):]
        top = max(speed or 1000, 1)
        for i, v in enumerate(hist):
            lvl = min(len(self.SPARK) - 1, int(v / top * (len(self.SPARK) - 1) + 0.5))
            attr = self.grad[min(len(self.grad) - 1, lvl * len(self.grad) // len(self.SPARK))] if self.grad \
                else self.color("cyan")
            self.put(y, x + i, self.SPARK[lvl], attr)

    def draw_job(self):
        j = self.job
        h, w = self.scr.getmaxyx()
        dur = int((j.ended or time.time()) - j.started)
        jobs = self.all_jobs()
        idx = jobs.index(j) + 1 if j in jobs else 0
        self.header(f" Process {idx}/{len(jobs)}: {j.name}  |  PID {j.proc.pid}  |  {j.status_label()}  |  "
                    f"{dur // 60}:{dur % 60:02d}  |  Log: {os.path.basename(j.logpath)}")
        body_h = h - 2
        wrapped = []
        for line in j.buf.snapshot():
            if not line:
                wrapped.append("")
            while line:
                wrapped.append(line[:w])
                line = line[w:]
        max_scroll = max(0, len(wrapped) - body_h)
        self.scroll = min(self.scroll, max_scroll)
        end = len(wrapped) - self.scroll
        for i, line in enumerate(wrapped[max(0, end - body_h):end]):
            attr = 0
            low = line.lower()
            if "error" in low or "failed" in low or "❌" in line:
                attr = self.color("red")
            elif "complete" in low or "✅" in line:
                attr = self.color("green")
            elif line.startswith("[") and "== " in line:
                attr = curses.A_BOLD
            self.put(1 + i, 0, line, attr)
        pos = "Live" if self.scroll == 0 else f"Scrolled Up {self.scroll} Lines (End = Live)"
        self.footer(f" Esc: Back | Tab: Next Process | PgUp/PgDn/Home/End: Scroll [{pos}] | "
                    f"Typed Keys + Enter Go to This Process | Ctrl+C: Quit")

    def ssh_shell(self, card):
        """Hand the real terminal to ssh (full colours, vim, htop...); scanning and flashing continue meanwhile."""
        curses.def_prog_mode()
        curses.endwin()
        print(f"\n{BOLD}Connecting to {self.m.a.user}@{card['ip']}  (Firmware {card['firmware']}){RESET}\n"
              f"Type 'exit' to Return to the Dashboard. Boards Keep Upgrading in the Background.\n", flush=True)
        self.m.event(f"SSH session to {card['ip']} opened (terminal)")
        rc, t0 = None, time.time()
        try:
            rc = subprocess.call(ssh_shell_cmd(card["ip"], self.m.a.user),
                                 env={**os.environ, "SSHPASS": self.m.a.password})
        except (KeyboardInterrupt, OSError) as e:
            print(f"\n{e or 'Interrupted'}", flush=True)
        self.m.event(f"SSH session to {card['ip']} ended")
        curses.reset_prog_mode()
        self.scr.clear()
        self.resize()
        if rc and time.time() - t0 < 15:
            self.flash_msg = (f"SSH to {card['ip']} Failed (Exit {rc}"
                              f"{': Wrong User or Password' if rc == 5 else ''})", time.time() + 8)

    def draw_connect(self):
        cards = self.m.connectable()
        self.card_sel = min(self.card_sel, max(0, len(cards) - 1))
        self.header(f" Connect to an Upgraded Card  |  {len(cards)} Online")
        self.put(2, 2, f"{'IP':17} {'MAC':19} {'Firmware':24}", curses.A_BOLD | curses.A_UNDERLINE)
        if not cards:
            self.put(4, 2, "No Upgraded Card Is Online. Plug One In - It Shows Up Here Within a Few Seconds.", curses.A_DIM)
        top = max(0, self.card_sel - (self.scr.getmaxyx()[0] - 6))
        for i, c in enumerate(cards[top:]):
            self.put(3 + i, 2, f"{c['ip']:17} {c['mac'] or '-':19} {c['firmware']:24}",
                     self.color("green") | (curses.A_REVERSE if i + top == self.card_sel else 0))
        h = self.scr.getmaxyx()[0]
        if self.flash_msg and time.time() < self.flash_msg[1]:
            self.put(h - 2, 2, self.flash_msg[0], self.color("yellow", True))
        self.footer(" Up/Down: Select | Enter: Open SSH | W: Reflash | 1-6 or Left/Right: Switch Tab | Esc: Boards | Ctrl+C: Quit")

    def draw_completed(self):
        h, w = self.scr.getmaxyx()
        rows = self.m.history.newest()
        self.header(f" Completed Boards  |  Today: {self.m.history.today()}  |  All: {len(rows)}  |  File: {HISTORY_FILE}")
        self.put(1, 1, f"{'#':>4}  {'Completed':19}  {'IP':15} {'MAC':17}  {'From':22} {'To':22} {'Minutes':>7} "
                       f"{'Attempts':>8}", curses.A_BOLD | curses.A_UNDERLINE)
        body = h - 3
        self.scroll = min(self.scroll, max(0, len(rows) - body))
        for i, r in enumerate(rows[self.scroll:self.scroll + body]):
            self.put(2 + i, 1, f"{len(rows) - self.scroll - i:>4}  {r['completed_at'].replace('T', ' '):19}  {r['ip']:15} "
                               f"{r['mac']:17}  {r['from_version'] or '-':22} {r['to_version']:22} "
                               f"{r['minutes'] or '-':>7} {r['attempts'] or '-':>8}", self.color("green"))
        self.footer(" 1-6 or Left/Right: Switch Tab | Up/Down/PgUp/PgDn: Scroll | Esc: Boards | Ctrl+C: Quit")

    def draw_events(self):
        h, w = self.scr.getmaxyx()
        self.header(f" Event Log ({len(self.m.events)} Events)  |  File: {self.m.event_log.name}")
        evs = list(self.m.events)
        body_h = h - 2
        self.scroll = min(self.scroll, max(0, len(evs) - body_h))
        end = len(evs) - self.scroll
        for i, (ts, msg, level) in enumerate(evs[max(0, end - body_h):end]):
            name, bold = EVENT_STYLE.get(level, ("", False))
            self.put(1 + i, 1, f"{ts}  {msg}", self.color(name, bold) if name else 0)
        self.footer(" 1-6 or Left/Right: Switch Tab | PgUp/PgDn/Home/End: Scroll | Esc: Boards | Ctrl+C: Quit")


# =========================================================================== startup

def find_sima_cli():
    p = shutil.which("sima-cli")
    if p:
        return p
    users = [os.environ.get("SUDO_USER"), pwd.getpwuid(os.getuid()).pw_name]
    for u in filter(None, users):
        try:
            cand = os.path.join(pwd.getpwnam(u).pw_dir, ".sima-cli/.venv/bin/sima-cli")
        except KeyError:
            continue
        if os.path.exists(cand):
            return cand
    return None


def sima_cli_python(sima_cli):
    """The interpreter of sima-cli's venv, read from the launcher's shebang."""
    try:
        with open(sima_cli) as f:
            first = f.readline().strip()
        if first.startswith("#!"):
            py = first[2:].split()[0]
            if os.path.exists(py):
                return py
    except OSError:
        pass
    return None


def flask_importable():
    try:
        import flask  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def sima_cli_importable():
    try:
        import sima_cli.update.netboot  # noqa: F401
        import sima_cli.update.netboot_device  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def build_parser():
    ap = argparse.ArgumentParser(description="Scan for SiMa Modalix boards and convert them to 3.0.x.")
    ap.add_argument("--subnet", default="10.42.0.0/24")
    ap.add_argument("--target", default="3.0.1", help="firmware version to install (default 3.0.1)")
    ap.add_argument("--engine", choices=["shared", "stock"], default="shared",
                    help="shared: one TFTP server, parallel flashes (default); "
                         "stock: run 'sima-cli bootimg' per board, one at a time")
    ap.add_argument("--parallel", type=int, default=8, help="max boards flashed at once (shared engine)")
    ap.add_argument("--retries", type=int, default=2,
                    help="automatic retries after a failed flash / verification (default 2, 0 = none)")
    ap.add_argument("--min-version", default="2.1.3",
                    help="minimum source version required by the conversion guide (default 2.1.3)")
    ap.add_argument("--allow-older", action="store_true",
                    help="also try boards older than --min-version (not covered by the guide)")
    ap.add_argument("--mac-prefixes", default=SIMA_MAC_PREFIX,
                    help="only devices whose MAC starts with one of these (comma-separated) are checked; "
                         "'any' checks every device (default: SiMa.ai's 68:e1:54)")
    ap.add_argument("--user", default="sima")
    ap.add_argument("--password", default="edgeai")
    ap.add_argument("--interval", type=float, default=3, help="seconds between network scans")
    ap.add_argument("--missing-scans", type=int, default=2,
                    help="consecutive missed scans before a board counts as unplugged")
    ap.add_argument("--missing-timeout", "--flash-missing-timeout", type=int, default=360,
                    help="seconds a Flashing / Verifying board may be off the network (rebooting) "
                         "before it counts as unplugged (default 360)")
    ap.add_argument("--netboot-timeout", type=int, default=900,
                    help="seconds to wait for a board to come up in NetBoot")
    ap.add_argument("--stall-timeout", type=int, default=300,
                    help="stop and retry a flash whose upload / eMMC write has not moved for this many seconds "
                         "(e.g. the board reset mid-write and the SSH session hangs); 0 = never")
    ap.add_argument("--verify-timeout", type=int, default=1200,
                    help="seconds to wait for the board to come back on the new firmware")
    ap.add_argument("--done-evict", type=int, default=60,
                    help="seconds after Done / Up to Date before the entry is removed automatically, "
                         "even if still plugged in (default 60, 0 = never)")
    ap.add_argument("--keep-unplugged", type=int, default=120,
                    help="seconds an UNPLUGGED row stays on the dashboard")
    ap.add_argument("--exclude", nargs="*", help="extra IPs to ignore")
    ap.add_argument("--sima-cli", default=None, help="path to sima-cli (auto-detected)")
    ap.add_argument("--dry-run", action="store_true", help="only report, never flash")
    ap.add_argument("--mode", choices=["cli", "web", "both"], default="cli",
                    help="cli: full-screen terminal dashboard (default); web: Flask web dashboard "
                         "(terminal prints events); both: terminal dashboard + web dashboard")
    ap.add_argument("--web-host", default="0.0.0.0",
                    help="web dashboard bind address (default 0.0.0.0 = all interfaces; "
                         "127.0.0.1 = this machine only)")
    ap.add_argument("--web-port", type=int, default=8080, help="web dashboard port (default 8080)")
    ap.add_argument("--logs-dir", default=None, help="folder for the run logs (default: logs/ next to this script)")
    ap.add_argument("--web-https", action="store_true",
                    help="serve the dashboard over HTTPS with a self-signed certificate (needed for browser "
                         "notifications when the page is opened from another computer)")
    ap.add_argument("--headless", action="store_true", help="no UI at all; print events only")
    ap.add_argument("--sima-python", default=None, help=argparse.SUPPRESS)
    # internal: child process modes
    ap.add_argument("--job", choices=["tftp", "flash"], help=argparse.SUPPRESS)
    ap.add_argument("--ip", help=argparse.SUPPRESS)
    ap.add_argument("--assets", help=argparse.SUPPRESS)
    ap.add_argument("--recovery", action="store_true", help=argparse.SUPPRESS)
    return ap


def main():
    ap = build_parser()
    ap.set_defaults(**load_saved_settings())
    args = ap.parse_args()
    if args.job:
        run_job(args)
        return

    args.parallel = max(1, args.parallel)
    args.sima_cli = args.sima_cli or find_sima_cli()
    missing = [t for t in ("nmap", "sshpass", "ssh") if not shutil.which(t)]
    if missing:
        sys.exit(f"Missing tools: {', '.join(missing)}  (sudo apt install {' '.join(missing)})")
    if not args.sima_cli:
        sys.exit("sima-cli not found. Install: curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash")
    ipaddress.ip_network(args.subnet)  # validate
    if args.headless:
        args.mode = "headless"
    want_web = args.mode in ("web", "both")
    if args.mode in ("cli", "both") and not sys.stdout.isatty():
        sys.exit("Not a terminal - use --mode web or --headless.")

    # Child jobs (TFTP server / flash) run on sima-cli's own Python; the manager needs Flask for web.
    args.sima_python = args.sima_python or sima_cli_python(args.sima_cli)
    if args.engine == "shared" and not args.dry_run:
        if not args.sima_python or subprocess.run(
                [args.sima_python, "-c", "import sima_cli.update.netboot"], capture_output=True).returncode:
            sys.exit("Cannot import sima_cli with sima-cli's Python. Use --engine stock, or pass --sima-cli.")
    local_venv = os.path.join(SCRIPT_DIR, ".venv", "bin", "python")
    manager_py = local_venv if os.path.exists(local_venv) else (args.sima_python or sys.executable)
    if want_web and not flask_importable() and not os.path.exists(local_venv):
        sys.exit(f"Flask is needed for the web dashboard:\n  python3 -m venv {SCRIPT_DIR}/.venv && "
                 f"{SCRIPT_DIR}/.venv/bin/pip install flask")

    # Root is needed for the ARP scan and UDP 69.
    if os.geteuid() != 0 or (want_web and not flask_importable()):
        if os.environ.get("_MODALIX_UPGRADE_REEXEC"):
            sys.exit("Cannot import flask with this Python. Install it: "
                     f"{SCRIPT_DIR}/.venv/bin/pip install flask")
        py = manager_py
        argv = [py, SCRIPT, "--sima-cli", args.sima_cli] + \
            (["--sima-python", args.sima_python] if args.sima_python else []) + sys.argv[1:]
        if os.geteuid() != 0:
            print_intro(args)
            # Skip the password prompt entirely if sudo is already cached.
            if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
                print(f"  {rgb(*SPECTRUM_RGB[3])}🔒 Root Is Needed{RESET} for the Network Scan and the "
                      f"NetBoot TFTP Server (UDP 69).", flush=True)
            prompt = f"  {rgb(*SPECTRUM_RGB[0])}{BOLD}Sudo Password for %u:{RESET} "
            argv = ["sudo", "-p", prompt, "env", "_MODALIX_UPGRADE_REEXEC=1", "_MBU_INTRO_SHOWN=1"] + argv
        else:
            os.environ["_MODALIX_UPGRADE_REEXEC"] = "1"
        os.execvp(argv[0], argv)

    os.environ.setdefault("ESCDELAY", "25")
    mgr = Manager(args)
    if os.environ.get("SUDO_UID"):            # keep the logs owned by the real user
        try:
            uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
            for p in (os.path.join(SCRIPT_DIR, "logs"), mgr.logs_dir):
                os.chown(p, uid, gid)
        except (OSError, KeyError, ValueError):
            pass

    try:
        if want_web:
            import webui                       # Flask app (web dashboard), same folder
            mgr.web_url = webui.start(mgr, args.web_host, args.web_port, https=args.web_https)
        if args.mode in ("web", "headless"):
            mgr.headless = True
            mgr.start()
            if sys.stdout.isatty() and not os.environ.get("_MBU_INTRO_SHOWN"):
                print_intro(args)
            print(f"ModaFleet - Modalix Platform Manager  2.1.x -> {args.target}", flush=True)
            if mgr.web_url:
                print(f"Web Dashboard: {mgr.web_url}", flush=True)
            print(f"Process Output Goes to {mgr.logs_dir}. Ctrl+C to Stop.", flush=True)
            while not mgr.restart_due():
                time.sleep(1)
        else:
            curses.wrapper(TUI(mgr).main)
    except KeyboardInterrupt:
        pass
    print("\nRestarting..." if mgr.restarting else "\nStopping...", flush=True)
    busy = mgr.shutdown()
    if busy:
        print("Warning: Interrupted While Flashing: " + ", ".join(d.name() for d in busy) +
              "\n  Those Boards May Be Left in NetBoot. Run This Script Again and Power-Cycle Them;"
              " They Will Be Recovered Automatically.")
    with mgr.lock:
        for d in mgr.rows():
            print(f"  {d.ip:15} {(d.mac or '-'):17} {state_label(d.state):12} {d.version_raw or '-'}")
    print(f"Completed This Session: {mgr.completed}, Failed: {mgr.failed}. Logs: {mgr.logs_dir}")
    if os.environ.get("SUDO_UID"):
        try:
            uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
            for root, dirs, files in os.walk(mgr.logs_dir):
                for n in dirs + files:
                    os.chown(os.path.join(root, n), uid, gid)
        except (OSError, KeyError, ValueError):
            pass
    sys.stdout.flush()
    if mgr.restarting:                        # same process, same root rights: no new sudo prompt
        os.environ["_MBU_INTRO_SHOWN"] = "1"
        os.execv(sys.executable, [sys.executable, SCRIPT] + sys.argv[1:])
    os._exit(0)


if __name__ == "__main__":
    main()
