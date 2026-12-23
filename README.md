# ModaFleet

**Modalix Platform Manager: plug in SiMa.ai Modalix boards, and they upgrade themselves.**

ModaFleet watches your bench network for Modalix boards. Plug one in, and it is found within seconds, its firmware is read,
and if it is not on 3.x it is converted to **3.0.1** (eLxr) through NetBoot + autoflash. Several boards flash in parallel.
When a board says **Done**, unplug it and plug in the next. Nothing to type per board, and it keeps running until you press Ctrl+C.

![Plugging boards in: each one is found, flashed in parallel and verified on 3.0.1, then unplugged](docs/img/upgrade.gif)

<sub>The GIFs come from the built-in demo mode (`./run.sh --demo`): the real dashboard, driven by simulated boards, about 3× faster than real time. A real upgrade takes about 9-12 minutes per board.</sub>

## Contents

- [Quick Start](#quick-start)
- [What It Does](#what-it-does)
- [What Sets ModaFleet Apart](#what-sets-modafleet-apart)
- [The Web Dashboard](#the-web-dashboard)
- [The Terminal Dashboard](#the-terminal-dashboard)
- [Connect to a Board](#connect-to-a-board)
- [Options](#options)
- [How It Works](#how-it-works)
- [Files It Keeps](#files-it-keeps)
- [Troubleshooting](#troubleshooting)
- [Demo Mode and the GIFs](#demo-mode-and-the-gifs)

## Quick Start

```bash
git clone https://github.com/dotimothy/ModaFleet.git
cd ModaFleet
./setup.sh          # nmap, sshpass, a Python venv with Flask, and sima-cli if it is missing
./run.sh            # terminal dashboard + web dashboard on http://localhost:8080
```

To see it without any hardware first:

```bash
./run.sh --demo     # simulated boards: no root, no sima-cli, nothing on the network is touched
```

ModaFleet asks for your sudo password when it starts: the network scan and the NetBoot TFTP server (UDP 69) need root.

**Requirements:** Linux (tested on Ubuntu), Python 3.9+, [sima-cli](https://developer.sima.ai) (`setup.sh` installs it
if it is missing), and one wired Ethernet port on the boards' subnet (default `10.42.0.0/24`), connected to a switch with the boards. Each board
needs only its Ethernet cable: no serial or USB connection. The host serves the boot images, so a
gigabit link to the switch matters: the dashboard shows how much of it is in use.

## What It Does

The upgrade follows SiMa.ai's guide [Convert 2.1.3 to 3.0.0](https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0)
and runs it for every board that shows up:

1. **Find.** It scans the subnet every few seconds. Devices whose MAC is not SiMa.ai's (`68:e1:54`), such as a switch, are listed as *Other Devices* and ignored.
2. **Check.** It logs in over SSH (`sima` / `edgeai` by default) and reads `/etc/buildinfo`. A board that is already on 3.x is marked *Up to Date*. A board that isn't a Modalix is ignored. A board older than 2.1.3 is flagged, because the guide needs 2.1.3 first.
3. **Flash.** The board is queued and flashed through NetBoot: U-Boot boots from this host over TFTP, then the eMMC image is copied and written. Up to 8 boards flash at once by default.
4. **Verify.** After the reboot, ModaFleet logs in again and confirms the board runs 3.0.1. Only then does it say **Done - Unplug Now**.
5. **Retry.** A failed flash is retried automatically, twice by default. A board that drops off the network mid-flash is retried as soon as it is back.
6. **Reflash, if needed.** Any board that isn't busy (Up to Date, Done, Failed, still in NetBoot) can be forced through a full NetBoot + flash again, even when it already runs 3.0.1: **Reflash** on its row or on the Connect tab, or `W` twice in the terminal.

You can plug boards in and pull them out at any time. A finished board's row clears itself, and every completed board is
recorded with its MAC, start and finish time, so you have a record of the batch.

## What Sets ModaFleet Apart

ModaFleet is built for one job: taking a pile of Modalix boards from 2.1.x to 3.0.1 on a bench, with as little human
attention per board as possible. That focus shapes how it differs from general flashing or provisioning tools:

| | ModaFleet |
|---|---|
| **Per-board effort** | None. Plugging a board in is the whole interaction: it is found, checked, queued, flashed and verified on its own, and the dashboard says when to unplug it. No IP to type, no command per board, no list of devices to maintain |
| **One network port** | The host needs a single Ethernet port, connected to a switch with the boards. Everything goes over that one link: discovery, SSH, NetBoot over TFTP and the image copy. No serial console, USB cable or second NIC per board, and nothing to rewire between boards |
| **Throughput** | Many boards at once (8 by default) from one shared TFTP server, with a hardened TFTP resend that keeps parallel NetBoot from silently truncating the 300 MB boot image |
| **Knows when it is really done** | A board is only *Done* after it reboots and ModaFleet logs in again and reads 3.0.1 from `/etc/buildinfo`. "The flash command exited" is not treated as success |
| **Hands off the wrong devices** | Only SiMa.ai MACs are considered, and only boards whose `/etc/buildinfo` says Modalix are touched. Boards already on 3.x are left alone, and boards too old for the conversion guide are flagged instead of flashed |
| **Recovers by itself** | Failed flashes are retried automatically. A board that drops off the network mid-flash, or is left in NetBoot by an interrupted run, is picked up again when it comes back |
| **Shows everything** | Live terminal and web dashboards with per-board progress, ETA, phase, link speed and host bandwidth, the full output of every process, desktop notifications, and a permanent log of every completed board (CSV) |
| **Stays useful after the upgrade** | Any upgraded board can be opened in a full SSH terminal from the browser, with fullscreen |
| **Built on the vendor's own path** | It runs SiMa.ai's documented NetBoot + autoflash steps from sima-cli, so the result is the same as the official guide, just orchestrated for a fleet |
| **Easy to adopt** | `./setup.sh` installs everything (including sima-cli) and `./run.sh --demo` shows the whole flow without hardware or root |

## The Web Dashboard

Open `http://<this-computer>:8080` from any machine on the network. Everything is in tabs, and keys **1-7** switch between them.

| Tab | What It Shows |
|---|---|
| **Overview** | Batch progress and estimated finish, the pipeline (Detected → Queued → Flashing → Verifying → Done), boards in progress, network use, recent completions, events and setup at a glance |
| **Boards** | One row per board: state, progress %, phase, ETA, firmware, transfer rate and link speed. Retry, Reflash or Evict from here. *Other Devices* lists what was ignored and why |
| **Processes** | The live output of every flash and of the TFTP server, as real terminals. Open several side by side |
| **Connect** | Every upgraded board that is online, with a Connect button (see below) |
| **Completed** | Every board ever completed, grouped by day, with Download CSV |
| **Events** | Everything that happened, newest first |
| **Network** | Host interface throughput over time (hover for exact values) and utilization of the link |

**On a phone** the same dashboard switches to an app-style layout: a bottom tab bar (Overview, Boards, Processes, Connect,
More), boards and history as cards, terminals sized to the screen, and a key row for SSH sessions (Esc, Tab, Ctrl, ^C,
arrows) since phone keyboards lack them.

The top bar has the TFTP server state, desktop notifications (a pop-up and a chime when a board completes or fails),
restart, settings and light/dark theme. Settings are changed live and saved for the next start.

> Browser notifications need a secure page: they work on `http://localhost:8080`, or anywhere with `--web-https`
> (a self-signed certificate; accept it once in the browser).

## The Terminal Dashboard

The same information without a browser, for SSH sessions and headless benches:

![The terminal dashboard: boards flashing, a flash process, then the completed list](docs/img/tui.gif)

| Key | Action |
|---|---|
| `1`-`6` or `←` `→` | Switch tab: Boards, Processes, Connect, Completed, Events, Settings |
| `↑` `↓` then `Enter` | Open the selected board's flash process (live output; you can type into it) |
| `Esc` | Back to Boards |
| `Tab` | Next process |
| `O` | Connect (SSH) to an upgraded board |
| `F` / `X` | Retry the failed boards / evict the selected row (press twice) |
| `W` | Force a reflash of the selected board, also on the Connect tab (press twice) |
| `T` | The TFTP server's output (`R` restarts it if it stopped) |
| `R` | Restart the dashboard. It waits for flashes in progress; press again to cancel |
| `Ctrl+C` | Quit |

`./run.sh` starts both dashboards. Use `--mode cli` or `--mode web` for just one.

## Connect to a Board

Any board that is online on the new firmware can be opened in a full SSH terminal, right in the browser. Colours, Tab
completion, arrow-key history, `Ctrl+C`, and full-screen programs like `top` and `vim` all work. An SSH session fills
the Processes tab like a window, and the ⛶ button (or a double-click on its title) makes it fullscreen.

![Connecting to an upgraded board from the web dashboard, then fullscreen](docs/img/terminal.gif)

Copy by selecting text, then `Ctrl+C`. Paste with `Ctrl+V`. On flash and TFTP panes, `Ctrl+C` is never sent, so a stray
keystroke cannot interrupt a flash.

## Options

Every option can also be changed live in Settings (except the ones marked *start only*).

| Option | Default | What It Does |
|---|---|---|
| `--subnet` | `10.42.0.0/24` | The network the boards are on (*start only*) |
| `--target` | `3.0.1` | Firmware to install (*start only*) |
| `--parallel` | `8` | Boards flashed at the same time |
| `--retries` | `2` | Automatic retries after a failed flash or verification |
| `--stall-timeout` | `300` | Seconds a flash's upload / eMMC write may stand still before it is stopped and retried, e.g. when the board reset mid-write and the SSH session hangs (`0` = never) |
| `--missing-timeout` | `360` | Seconds a flashing / rebooting board may be off the network before it counts as unplugged |
| `--done-evict` | `60` | Seconds after Done / Up to Date before the row clears itself (`0` = never) |
| `--mac-prefixes` | `68:e1:54` | Only these MAC prefixes are treated as boards (`any` = every device) |
| `--user` / `--password` | `sima` / `edgeai` | SSH login for every board (the password is never saved) |
| `--interval` | `3` | Seconds between network scans |
| `--mode` | `both` via `run.sh` | `cli`, `web` or `both` (*start only*) |
| `--web-port` / `--web-host` | `8080` / `0.0.0.0` | Where the web dashboard listens (*start only*) |
| `--web-https` | off | HTTPS with a self-signed certificate, for notifications from other computers (*start only*) |
| `--engine` | `shared` | `shared`: one TFTP server, parallel flashes. `stock`: plain `sima-cli bootimg` per board, one at a time (*start only*) |
| `--dry-run` | off | Find and check boards, but never flash (*start only*) |

`./run.sh --help` lists the rest (timeouts, `--exclude`, `--logs-dir`, `--headless`, …).

## How It Works

```
                 ┌──────────────────────── ModaFleet (root) ────────────────────────┐
  ARP scan ───▶  │  Manager: devices by MAC, queue, retries, history, settings      │ ──▶ terminal dashboard (curses)
  SSH check ──▶  │    ├─ TFTP server process  (one, shared by every board)          │ ──▶ web dashboard (Flask, JSON polling)
                 │    └─ flash process × N    (NetBoot → copy → eMMC → reboot)      │
                 └──────────────────────────────────────────────────────────────────┘
```

- **Single file core.** `modalix_batch_upgrade.py` is the manager and both kinds of child process. `webui.py` and `web/` are the web dashboard.
- **Shared engine.** sima-cli's own NetBoot steps run as child processes on sima-cli's Python, with one TFTP server for every board instead of one per board. That is what makes parallel flashing possible.
- **Patient TFTP.** The stock TFTP server gives up after 3 retries with a 2 s timer that a busy server does not reset. With several boards booting at once, one lost packet truncates the 300 MB boot image, and the board never comes up. ModaFleet resends after 1 s, up to 90 times.
- **Every process runs in a pseudo-terminal.** You see exactly what sima-cli prints, can type into it, and the web terminals are real ([xterm.js](https://xtermjs.org), bundled in `web/vendor/`, MIT).
- **Progress and ETA** come from the flash output (NetBoot, image copy %, eMMC write bytes), weighted by phase times learned from earlier boards.

## Files It Keeps

All next to the script, and all ignored by git:

| Path | What |
|---|---|
| `logs/<date-time>/` | One folder per run: `events.log` plus the full output of every flash, the TFTP server and SSH sessions |
| `completed.csv` | Every completed board: time, IP, MAC, from → to version, duration, attempts |
| `settings.json` | Settings changed in the dashboards (never the password) |
| `.cache/` | Learned phase times, image sizes, and the self-signed HTTPS certificate |

## Troubleshooting

| Symptom | What to Do |
|---|---|
| A board stays on *Booting · Waiting for SSH* | It answers on the network but not on SSH: still booting, or not a Modalix. If it never changes, Evict it |
| *Login Failed* | Wrong `--user` / `--password`. Change it in Settings; the board is retried |
| *Needs 2.1.3* | The guide starts from 2.1.3: run `sima-cli update` on the board first, or start with `--allow-older` |
| *Failed* after retries | Open its process (Boards → click the row) to see the error, power-cycle the board, then Retry |
| A flash sits at the same % for minutes | The board probably reset mid-write and the SSH session hung. After `--stall-timeout` (5 min) it is stopped and retried by itself; the retry goes straight to the eMMC write if the board is still in NetBoot. If it keeps happening on one board, check its power supply and cable |
| A board says 3.0.1 but misbehaves | Reflash it: a full NetBoot + flash from scratch, whatever it runs now |
| A board is listed under *Other Devices* with *MAC Vendor Unknown* | Its MAC is not a SiMa.ai address (68:e1:54), e.g. mis-programmed. Unknown-vendor devices are checked over SSH anyway and moved to Boards when `/etc/buildinfo` says Modalix. *No SSH* / *SSH Login Failed* means the check could not log in yet (it retries every 30 s) |
| A device that isn't a board shows up | It is under *Other Devices* if its MAC isn't SiMa.ai's. Otherwise Evict it, or set `--mac-prefixes` |
| Slow image copies | Check the *Link* column and the Network tab: the host and every board should be on 1 Gb/s |
| Quit by accident during a flash | Start again and power-cycle the board: a board left in NetBoot is recovered automatically |

## Demo Mode and the GIFs

`./run.sh --demo` runs the real program with simulated boards. They plug in on a schedule: three that need the upgrade,
one already on 3.0.1, and a network switch that is ignored. Each one goes through a compressed flash with realistic
output, and each is "unplugged" after it is done. The run then repeats. Nothing touches the network, sima-cli or root.
Logs and history go to a temporary folder. **Connect** opens a local demo shell, not a board.

The GIFs in this README are recorded from that demo with headless Chrome:

```bash
.venv/bin/pip install pillow
.venv/bin/python docs/demo/record.py            # writes docs/img/upgrade.gif, terminal.gif, tui.gif
```
