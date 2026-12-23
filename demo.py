#!/usr/bin/env python3
"""
ModaFleet demo mode: the real dashboards (terminal + web) driven by simulated boards.

Nothing touches the network or real hardware: boards are plugged in on a schedule, every one that
is not on 3.x is "upgraded" by a simulated flash that prints the same steps as a real one (about a
minute instead of ~10), then reboots into 3.0.1 and can be unplugged. One board is already on 3.0.1,
and a network switch shows how devices that are not a Modalix are ignored.

    ./run.sh --demo                 # terminal + web dashboard on http://localhost:8080
    ./run.sh --demo --mode web      # web only

No root, no sima-cli and no boards needed. Logs, settings and history go to a temporary folder.
"""

import json
import os
import random
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# One run of the demo. t = seconds after start; unplug = seconds after the board is Done.
SCHEDULE = [
    {"t": 3, "ip": "10.42.0.21", "mac": "68:e1:54:07:23:10", "fw": "2.1.3_master_B1741"},
    {"t": 9, "ip": "10.42.0.22", "mac": "68:e1:54:07:23:28", "fw": "2.1.3_master_B1741"},
    {"t": 15, "ip": "10.42.0.23", "mac": "68:e1:54:07:23:34", "fw": "3.0.1_master_B2798"},
    {"t": 19, "ip": "10.42.0.2", "mac": "94:18:65:7f:2f:91", "fw": None},          # a NETGEAR switch
    {"t": 24, "ip": "10.42.0.24", "mac": "68:e1:54:07:23:3c", "fw": "2.1.3_master_B1741"},
]
if os.environ.get("MODAFLEET_DEMO_BADMAC"):     # a board whose MAC was mis-programmed (not SiMa.ai's 68:e1:54)
    SCHEDULE[-1]["mac"] = "68:51:54:07:23:3c"
UNPLUG_AFTER_DONE = float(os.environ.get("MODAFLEET_DEMO_UNPLUG", 14))   # a person walks over and unplugs the board
TARGET_FW = "3.0.1_master_B2798"
FLASH_S = {"netboot": 11, "upload": 12, "write": 14, "verify": 7}    # simulated phase lengths
IMG = "/tmp/sima-cli/netboot/c287cc916ad3d2b4e2949584/content/elxr-palette-modalix-3.0.1-arm64.img.gz"
STATE = os.environ.get("MODAFLEET_DEMO_DIR")


# --------------------------------------------------------------------------- simulated child jobs
def say(s="", end="\n"):
    sys.stdout.write(s + end)
    sys.stdout.flush()


def stamp():
    return time.strftime("[%H:%M:%S]")


def board_file(ip):
    return os.path.join(STATE, f"board-{ip}.json")


def write_board(ip, **kw):
    try:
        with open(board_file(ip)) as f:
            b = json.load(f)
    except (OSError, ValueError):
        b = {}
    b.update(kw)
    tmp = board_file(ip) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(b, f)
    os.replace(tmp, board_file(ip))


def fake_tftp():
    say("== Preparing NetBoot Images for 3.0.1 (Downloaded Once, Then Cached) ==")
    time.sleep(1.2)
    say("♻️  Reusing prepared netboot cache: /tmp/sima-cli/netboot/c287cc916ad3d2b4e2949584")
    say(f"eMMC Image: ['{IMG}']")
    with open(sys.argv[sys.argv.index("--assets") + 1], "w") as f:
        json.dump({"demo": True}, f)
    say("== TFTP Server Listening on UDP 69 - Ready for Boards ==")
    served = set()
    while True:
        time.sleep(0.5)
        for name in sorted(os.listdir(STATE)):
            if not name.startswith("board-") or not name.endswith(".json"):
                continue
            ip = name[6:-5]
            try:
                with open(os.path.join(STATE, name)) as f:
                    b = json.load(f)
            except (OSError, ValueError):
                continue
            if b.get("phase") == "netboot" and (ip, b.get("run")) not in served:
                served.add((ip, b.get("run")))
                for fn, size in (("netboot.scr.uimg", 2325), ("modalix-kontron_16g.dtb", 134735),
                                 ("fitImage", 23470238), ("simaai-image-palette-modalix.cpio.gz", 284369920)):
                    say(f"{stamp()} TFTP: {ip} Is Downloading {fn}")
                    time.sleep(0.15)
                    say(f"✅ Transfer to {ip} complete: {size} bytes in {size / 5.6e6:.2f} s "
                        f"({size * 8 / 1000 / max(size / 5.6e6, 0.01):.2f} kbps)")


def fake_flash():
    ip = sys.argv[sys.argv.index("--ip") + 1]
    run = time.time()
    say(f"{stamp()} == Step 1/4: Configure U-Boot on {ip} to NetBoot From This Host ==")
    say(f"{stamp()} TFTP Server Address for This Board: 10.42.0.1")
    time.sleep(0.8)
    for line in ("Setting boot_targets=net", "boot_targets=net", "serverip=10.42.0.1", f"ipaddr={ip}"):
        say(line)
        time.sleep(0.15)
    say(f"Reboot scheduled for {ip}. Keep this program running to serve images through TFTP.")
    say(f"{stamp()} Reboot Into NetBoot Scheduled.")
    say(f"{stamp()} == Step 2/4: Waiting for the Board to Boot From the Network ==")
    write_board(ip, phase="netboot", run=run, offline_until=time.time() + 4)
    time.sleep(FLASH_S["netboot"])
    say(f"{stamp()} Board Is Up in the NetBoot Environment at {ip}")
    say(f"{stamp()} == Step 3/4: Checking Flash Readiness ==")
    say(f"Probing SSH/transfer readiness on {ip} (attempt 1/8)...")
    time.sleep(1.2)
    say(f"{stamp()} == Step 4/4: Writing the Image to eMMC (Do Not Unplug) ==")
    say(f"📡 Selected client: {ip}")
    say(f"📤 Uploading {IMG} → /tmp/elxr-palette-modalix-3.0.1-arm64.img.gz")
    write_board(ip, phase="upload")
    steps = 40
    for i in range(steps + 1):
        pct = i * 100 // steps
        bar = "█" * (pct * 30 // 100) + " " * (30 - pct * 30 // 100)
        say(f"\r📤 elxr-palette-modalix-3.0.1-arm64.img.gz: {pct:3d}%|{bar}| "
            f"{1.68 * pct / 100:.2f}G/1.68G [00:{i // 2:02d}<00:{(steps - i) // 2:02d}, 78.9MB/s]",
            end="\n" if i == steps else "")
        time.sleep(FLASH_S["upload"] / steps)
    say("✅ Upload complete")
    say("🚀 Running on remote: Preparing eMMC")
    write_board(ip, phase="write")
    raw = 7_516_192_768
    steps = 28
    for i in range(1, steps + 1):
        done = raw * i // steps
        say(f"↦ {done} bytes ({done / 1e9:.1f} GB, {done / 2**30:.1f} GiB) copied, {i * 0.5:.0f} s, 540 MB/s")
        time.sleep(FLASH_S["write"] / steps)
        mark = os.path.join(tempfile.gettempdir(), f"modafleet-demo-stall-{ip}-{os.getppid()}")
        if i == 8 and os.environ.get("MODAFLEET_DEMO_STALL") == ip and not os.path.exists(mark):
            open(mark, "w").close()                 # once: the board "resets", the session hangs, a spinner keeps going
            while True:
                for c in "|/-\\":
                    say(c, end="\r"); time.sleep(0.5)
    say("🚀 Running on remote: Finalizing eMMC partitions")
    time.sleep(0.6)
    say("↦ eMMC partition table repaired and refreshed.")
    say("✅ Flash completed.")
    say("🚀 Running on remote: Scheduling reboot into eMMC")
    write_board(ip, phase="reboot", fw=TARGET_FW, offline_until=time.time() + FLASH_S["verify"] / 2,
                booted=time.time() + FLASH_S["verify"] / 2)
    say(f"{stamp()} Flash Complete - Reboot Into eMMC Scheduled. The Manager Will Verify the New Firmware.")


# --------------------------------------------------------------------------- the manager, simulated network
def run_manager():
    import modalix_batch_upgrade as m

    global STATE
    state = STATE = tempfile.mkdtemp(prefix="modafleet-demo-")
    os.environ["MODAFLEET_DEMO_DIR"] = state
    m.SCRIPT = os.path.abspath(__file__)                      # child jobs are the simulated ones above
    m.SETTINGS_FILE = os.path.join(state, "settings.json")
    m.HISTORY_FILE = os.path.join(state, "completed.csv")
    m.PHASE_TIMES_FILE = os.path.join(state, "phase-times.json")
    m.RAW_CACHE = os.path.join(state, "image-sizes.json")
    m.DEFAULT_PHASE_S.update({"setup": 4, "netboot": FLASH_S["netboot"], "ready": 1.5, "upload": FLASH_S["upload"],
                              "write": FLASH_S["write"], "finalize": 1.5, "verify": FLASH_S["verify"]})
    m.NETBOOT_EST_S, m.VERIFY_EST_S = FLASH_S["netboot"], FLASH_S["verify"]
    m.load_saved_settings = lambda: {}
    m.os.geteuid = lambda: 0                                   # nothing here needs root
    m.local_ips = lambda: {"10.42.0.1", "127.0.0.1"}
    m.ImageSizer.get = lambda self, path: 7_516_192_768 if path else None
    real_which = m.shutil.which
    m.shutil.which = lambda t, *a, **k: f"/usr/bin/{t}" if t in ("nmap", "sshpass", "ssh") else real_which(t, *a, **k)

    t0 = time.time()
    if os.environ.get("MODAFLEET_DEMO_START"):           # recorder: tell it where the demo keeps its state
        with open(os.environ["MODAFLEET_DEMO_START"], "w") as f:
            json.dump({"state": state}, f)
    with open(os.path.join(state, "start.json"), "w") as f:
        json.dump({"t0": t0, "schedule": SCHEDULE, "unplug": UNPLUG_AFTER_DONE}, f)
    plugged = {}            # ip -> schedule entry
    done_at = {}

    def board(ip):
        try:
            with open(board_file(ip)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def arp_scan(subnet):
        now = time.time()
        for e in SCHEDULE:
            if e["ip"] not in plugged and e["ip"] not in done_at and now - t0 >= e["t"]:
                plugged[e["ip"]] = e
                write_board(e["ip"], fw=e["fw"], phase="idle", booted=now + (6 if e["fw"] else 0))
        for ip, t in list(done_at.items()):
            if t and now - t > UNPLUG_AFTER_DONE and ip in plugged:
                del plugged[ip]
        return {ip: e["mac"] for ip, e in plugged.items() if board(ip).get("offline_until", 0) < now}, None

    def port_open(ip, port=22, timeout=1.5):
        b = board(ip)
        return bool(b.get("fw")) and time.time() >= max(b.get("booted", 0), b.get("offline_until", 0))

    def ssh_probe(ip, *a, **k):
        b = board(ip)
        if not b.get("fw"):
            return {"ok": False, "error": "ssh: connect to host port 22: Connection refused"}
        up = time.time() - b.get("booted", t0)
        return {"ok": True, "buildinfo": f"MACHINE = modalix\nSIMA_BUILD_VERSION = {b['fw']}",
                "model": "SiMa.ai Modalix Kontron 16GB", "cmdline": "root=/dev/mmcblk0p3", "uptime": max(up, 1.0),
                "netboot": False, "link": ("end0", 1000, "full")}

    rc = os.path.join(state, "bashrc")
    with open(os.path.join(state, "buildinfo"), "w") as f:
        f.write(f"MACHINE = modalix\nDISTRO = elxr\nSIMA_BUILD_VERSION = {TARGET_FW}\n")
    with open(rc, "w") as f:
        f.write(f'PS1="\\[\\e[1;32m\\]sima@modalix\\[\\e[0m\\]:\\[\\e[1;34m\\]~\\[\\e[0m\\]$ "\n'
                f'cat() {{ if [ "$1" = /etc/buildinfo ]; then command cat {state}/buildinfo; else command cat "$@"; fi; }}\n'
                'hostname() { echo modalix; }\nuname() { echo "Linux modalix 6.1.0-elxr aarch64"; }\n'
                f'cd {state}\nclear\necho "Linux modalix 6.1.0-elxr aarch64  (ModaFleet demo shell - runs on this computer)"\n')
    m.ssh_shell_cmd = lambda ip, *a, **k: ["bash", "--rcfile", rc, "-i"]

    class DemoNet(m.NetMonitor):
        def __init__(self, subnet):
            super().__init__(subnet)
            self.iface, self.speed, self.duplex = "enp3s0", 1000, "full"

        def sample(self):
            ups = [e["ip"] for e in SCHEDULE if board(e["ip"]).get("phase") == "upload"]
            peers = {}
            for ip in ups:
                peers[ip] = {"tx_bps": 930e6 / len(ups) * random.uniform(0.93, 1.0), "rx_bps": 1.2e6}
            tftp = sum(1 for e in SCHEDULE if board(e["ip"]).get("phase") == "netboot")
            self.peers = peers
            self.tx_bps = sum(p["tx_bps"] for p in peers.values()) + tftp * random.uniform(35e6, 48e6) + 0.2e6
            self.rx_bps = 1.5e6 * (len(ups) + 1)
            self.peak_bps = max(self.peak_bps, self.tx_bps)
            self.history.append(round(self.tx_bps / 1e6, 1))
            self.samples += 1

    m.NetMonitor = DemoNet
    m.arp_scan, m.port_open, m.ssh_probe = arp_scan, port_open, ssh_probe

    # Note when a board is Done, so it can be "unplugged" a little later.
    orig_record = m.Manager._record_done

    def record_done(self, d, raw, now):
        done_at[d.ip] = now
        return orig_record(self, d, raw, now)
    m.Manager._record_done = record_done
    orig_check = m.Manager._check

    def check(self, d):
        orig_check(self, d)
        if d.state == m.UP_TO_DATE and d.ip not in done_at:
            done_at[d.ip] = time.time()
    m.Manager._check = check

    def loop():                       # the whole run repeats, so the demo can be left open
        cycle = max(e["t"] for e in SCHEDULE) + 120
        while True:
            time.sleep(1)
            if time.time() - t0 > cycle and not plugged:
                break
    threading.Thread(target=loop, daemon=True).start()

    argv = [a for a in sys.argv[1:] if a != "--demo"]
    sys.argv = [m.SCRIPT, "--engine", "shared", "--sima-cli", m.SCRIPT, "--sima-python", sys.executable,
                "--interval", "1", "--done-evict", "0", "--keep-unplugged", "8", "--parallel", "8",
                "--logs-dir", os.path.join(state, "logs")] + argv
    os.environ["_MODALIX_UPGRADE_REEXEC"] = "1"
    stub = os.path.join(state, "stub", "sima_cli", "update")     # satisfies the "is sima-cli installed" check
    os.makedirs(stub)
    for d in (os.path.dirname(stub), stub):
        open(os.path.join(d, "__init__.py"), "w").close()
    open(os.path.join(stub, "netboot.py"), "w").close()
    os.environ["PYTHONPATH"] = os.path.join(state, "stub")
    m.main()


if __name__ == "__main__":
    if "--job" in sys.argv:
        job = sys.argv[sys.argv.index("--job") + 1]
        try:
            fake_tftp() if job == "tftp" else fake_flash()
        except KeyboardInterrupt:
            pass
        sys.exit(0)
    run_manager()
