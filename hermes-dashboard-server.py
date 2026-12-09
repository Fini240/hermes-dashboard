#!/usr/bin/env python3
"""
hermes-dashboard — browser dashboard for the Strata PC + Hermes token usage.

Runs a small local server on the Mac. A background thread polls the PC
(sysfs over SSH), Strata, and ~/.hermes/state.db; the page fetches
that cached snapshot, so the browser never waits on SSH.

    ./hermes-dashboard-server.py            # then open http://localhost:8765
    ./hermes-dashboard-server.py -p 9000    # different port

Stdlib only — no pip install.
"""

import argparse
import base64
import concurrent.futures
import ipaddress
import json
import math
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Every address below can be overridden from the environment, so one copy of
# this file serves both hosts: the Mac uses the defaults, zimaos passes its own
# values in (see docker-compose.yml next to this file). Keeping it one file
# means a fix here reaches both instead of drifting across a forked copy.
HOST = os.environ.get("HERMES_PC_HOST", "192.168.1.50")
# Display-only: the machine name in the header/title, and the GPU model shown
# on the GPU card. Nothing reports the GPU name, so this is a label, not a probe.
PC_NAME = os.environ.get("HERMES_PC_NAME", "pc")
GPU_LABEL = os.environ.get("HERMES_GPU_LABEL", "GPU")
STATE_DB = os.path.expanduser(os.environ.get("HERMES_STATE_DB", "~/.hermes/state.db"))
# Strata (the alternative engine, see pc-setup/llm-engine). Its /metrics feeds
# the model-state card while it holds the GPU. Empty URL = not set up.
STRATA_URL = os.environ.get("HERMES_STRATA_URL", "").rstrip("/")
STRATA_KEY = os.environ.get("HERMES_STRATA_KEY", "")
POLL_SECONDS = 2.0
# Nobody has looked at the page for IDLE_AFTER seconds: probe the PC only every
# IDLE_POLL_SECONDS. Each probe is an ssh round trip plus a ~3 KB command that
# tailscaled logs into the PC's journal, so an unwatched dashboard should not
# keep doing it every 2 s. A page request wakes the poller at once.
IDLE_AFTER = 60.0
IDLE_POLL_SECONDS = 20.0
# Everything RAPL and the GPU sensor cannot see: chipset, RAM, NVMe, fans,
# USB. A rough constant, so the wall figure is labelled an estimate.
SYSTEM_OVERHEAD_W = 55.0
PSU_EFFICIENCY = 0.90

# --- wake-on-lan -----------------------------------------------------------
# The PC's wired NIC. `ethtool <iface> | grep Wake-on` must report "g" or the
# card ignores magic packets; set it with `ethtool -s <iface> wol g`.
MAC = os.environ.get("HERMES_PC_MAC", "aa:bb:cc:dd:ee:ff")
# The PC's home subnet, used both to decide "am I on the same LAN as the PC"
# and as the directed-broadcast target for the magic packet.
LAN_PREFIX = os.environ.get("HERMES_LAN_PREFIX", "192.168.1.")
LAN_BCAST = LAN_PREFIX + "255"
# Magic packets are layer-2 broadcast and do NOT traverse Tailscale. Away from
# home the packet must be emitted by something already on the PC's LAN; zimaos
# sits on both networks, so we ask it to do the shouting.
RELAY_HOST = os.environ.get("HERMES_RELAY_SSH_HOST", "")
# Dashboard on a box that shares the PC's LAN. Reached over Tailscale from
# anywhere; ?direct=1 tells it to broadcast itself and never relay onward,
# which stops two dashboards bouncing a wake request between each other.
RELAY_URL = os.environ.get(
    "HERMES_WAKE_RELAY_URL", "")

SSH_OPTS = [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
    "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/.hermes-dash-%r@%h",
    "-o", "ControlPersist=120s", "-o", "StrictHostKeyChecking=accept-new",
    # A PC that went to sleep under an open master connection otherwise leaves
    # ssh waiting on a dead TCP session; this drops it after ~10 s.
    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
]

# On the Mac the agent supplies the key. In a container there is no agent, so
# the key and its known_hosts file are passed in explicitly; IdentitiesOnly
# stops ssh from offering anything else and tripping MaxAuthTries.
_SSH_KEY = os.environ.get("HERMES_SSH_KEY")
if _SSH_KEY:
    SSH_OPTS += [
        "-i", _SSH_KEY, "-o", "IdentitiesOnly=yes",
        "-o", "UserKnownHostsFile=" + os.environ.get(
            "HERMES_KNOWN_HOSTS", os.path.join(os.path.dirname(_SSH_KEY), "known_hosts")),
    ]

PROBE = r"""
# NVIDIA (2x RTX 3060 since 08.12.2026): one nvgpuN= line per card, raw CSV; the
# server sums/averages them and fills the page's per-card list. utilization.gpu
# is already averaged over the driver's sample window, so one read is enough.
_nv=
command -v nvidia-smi >/dev/null 2>&1 && _nv=$(nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu,temperature.memory,power.draw,power.limit,fan.speed,pcie.link.gen.current,pcie.link.width.current,pcie.link.gen.max,pcie.link.width.max,name --format=csv,noheader,nounits 2>/dev/null)
[ -n "$_nv" ] && printf '%s\n' "$_nv" | awk -F', *' '{print "nvgpu" $1 "=" $0}'
# AMD (amdgpu sysfs), only when no NVIDIA card answered
[ -n "$_nv" ] || for c in /sys/class/drm/card*/device; do
  [ -f "$c/gpu_busy_percent" ] || continue
  # gpu_busy_percent is an instant reading that jumps between 0 and 100 while a
  # model runs; five reads 0.1 s apart give a figure that means something.
  _b=0; _n=0
  for _i in 1 2 3 4 5; do
    _v=$(cat "$c/gpu_busy_percent" 2>/dev/null) && [ -n "$_v" ] && { _b=$((_b+_v)); _n=$((_n+1)); }
    [ $_i -lt 5 ] && sleep 0.1
  done
  [ $_n -gt 0 ] && echo "gpu_busy=$(awk -v b=$_b -v n=$_n 'BEGIN{printf "%.1f", b/n}')"
  echo "vram_used=$(cat $c/mem_info_vram_used 2>/dev/null)"
  echo "vram_total=$(cat $c/mem_info_vram_total 2>/dev/null)"
  for h in $c/hwmon/hwmon*/; do
    # Every temperature by its label (amdgpu: edge, junction, mem). The dashboard
    # shows junction: edge reads ~55 °C while junction is at 93.
    for t in ${h}temp*_input; do
      [ -r "$t" ] || continue
      l=$(cat "${t%_input}_label" 2>/dev/null | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_')
      [ -n "$l" ] || { l=${t##*/}; l=${l%_input}; }
      echo "gpu_temp_$l=$(cat "$t" 2>/dev/null)"
      [ -r "${t%_input}_crit" ] && echo "gpu_temp_${l}_crit=$(cat "${t%_input}_crit" 2>/dev/null)"
    done
    # power1_average is gone on newer kernels for some cards; power1_input replaces it.
    echo "gpu_power=$(cat ${h}power1_average 2>/dev/null || cat ${h}power1_input 2>/dev/null)"
    echo "gpu_power_cap=$(cat ${h}power1_cap 2>/dev/null)"
    echo "gpu_fan=$(cat ${h}fan1_input 2>/dev/null)"
    echo "gpu_fan_max=$(cat ${h}fan1_max 2>/dev/null)"
  done
  # PCIe link. Navi cards sit behind their own internal switch whose ports always
  # report full speed, so walk up every bridge to the root port and keep the
  # slowest link: that is the real slot link (here 8 GT/s x16 at 0000:09:00.0).
  _x=$(readlink -f "$c")
  while [ -r "$_x/current_link_speed" ]; do
    echo "$(cut -d' ' -f1 "$_x/current_link_speed" 2>/dev/null) $(cat "$_x/current_link_width" 2>/dev/null) $(cut -d' ' -f1 "$_x/max_link_speed" 2>/dev/null) $(cat "$_x/max_link_width" 2>/dev/null)"
    _x=${_x%/*}
  done | awk '$1+0>0 && $2+0>0 {
      if(!n||$1+0<s)s=$1+0; if(!n||$2+0<w)w=$2+0
      if($3+0>0&&(!ms||$3+0<ms))ms=$3+0; if($4+0>0&&(!mw||$4+0<mw))mw=$4+0; n++ }
    END{ if(n){ print "pcie_speed="s; print "pcie_width="w; print "pcie_max_speed="ms; print "pcie_max_width="mw } }'
  break
done
awk '/MemTotal/{print "mem_total="$2} /MemAvailable/{print "mem_avail="$2}' /proc/meminfo
# RAPL is cumulative microjoules; the timestamp read right beside it makes the
# watts figure independent of how long ssh took to deliver the answer.
echo "cpu_energy=$(cat /sys/class/powercap/intel-rapl:0/energy_uj 2>/dev/null)"
echo "now_ns=$(date +%s%N)"
echo "cpu_energy_max=$(cat /sys/class/powercap/intel-rapl:0/max_energy_range_uj 2>/dev/null)"
for h in /sys/class/hwmon/hwmon*/; do
  # Hottest of Tctl and the per-CCD dies, not just temp1.
  [ "$(cat $h/name 2>/dev/null)" = "k10temp" ] && echo "cpu_temp=$(cat ${h}temp*_input 2>/dev/null | sort -n | tail -1)" && break
done
awk '{s+=$1; if($1>m)m=$1; n++} END{if(n){printf "cpu_freq=%d\ncpu_freq_max=%d\n", s/n, m}}' /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq 2>/dev/null
echo "cpu_stat=$(head -1 /proc/stat)"
# Network: bytes through the real network cards only (lo, tailscale0, docker and
# other virtual links live under /sys/devices/virtual and would count the same
# traffic twice). Cumulative, so the server turns two probes into a rate.
_rx=0; _tx=0
for _i in /sys/class/net/*; do
  case "$(readlink -f "$_i")" in */virtual/*) continue ;; esac
  _rx=$((_rx + $(cat "$_i/statistics/rx_bytes" 2>/dev/null || echo 0)))
  _tx=$((_tx + $(cat "$_i/statistics/tx_bytes" 2>/dev/null || echo 0)))
done
echo "net_rx=$_rx"
echo "net_tx=$_tx"
# What is downloading. Known downloaders report how far they are (dl_* lines);
# the server adds totals and speed. hf (Hugging Face CLI): bytes in the partial
# files it holds open, plus its command line for repo and file names.
for _p in $(pgrep -f 'bin/hf download|huggingface-cli download' 2>/dev/null); do
  _d=0
  for _f in $(for _x in /proc/$_p/fd/*; do readlink "$_x"; done 2>/dev/null | grep '\.incomplete$' | sort -u); do
    _d=$((_d + $(stat -c %s "$_f" 2>/dev/null || echo 0)))
  done
  echo "dl_hf_$_p=$_d|$(tr '\0' '\037' < /proc/$_p/cmdline 2>/dev/null)"
done
# Steam keeps its own counters in each game's manifest; only titles whose update
# is running (StateFlags 256/1024, not paused 512) and not yet complete.
for _m in $(sed -n 's/.*"path"[[:space:]]*"\(.*\)".*/\1/p' /home/*/.local/share/Steam/steamapps/libraryfolders.vdf 2>/dev/null | sort -u); do
  for _a in "$_m"/steamapps/appmanifest_*.acf; do
    [ -r "$_a" ] && awk -F'"' -v id="${_a##*_}" '$2=="name"&&!n{n=$4} $2=="StateFlags"{f=$4} $2=="BytesToDownload"{t=$4} $2=="BytesDownloaded"{d=$4}
      END{ if(t+0>0 && d+0<t+0 && (int(f/256)%2 || int(f/1024)%2) && !(int(f/512)%2)) { sub(/\.acf$/,"",id); print "dl_steam_" id "=" d "|" t "|" n } }' "$_a"
  done
done
# pacman: what has arrived so far (it does not tell the total in advance)
if pgrep -x pacman >/dev/null 2>&1; then
  _n=0; _d=0
  for _f in /var/cache/pacman/pkg/*.part; do [ -f "$_f" ] || continue; _n=$((_n+1)); _d=$((_d + $(stat -c %s "$_f"))); done
  [ $_n -gt 0 ] && echo "dl_pacman=$_d|$_n"
fi
# Pictures being made (stable-diffusion.cpp's sd-cli, from the dashboard or a
# benchmark): its log (stdout) says how far it is. One line per process:
# model file|seconds running|log path|te done|sampling started|sampling done|
# decode done|steps|last bar kind (step/load)|bar k|bar n|file being loaded|load done
for _p in $(pgrep -x sd-cli 2>/dev/null); do
  _l=$(readlink /proc/$_p/fd/1 2>/dev/null); [ -f "$_l" ] || continue
  _m=$(tr '\0' '\n' < /proc/$_p/cmdline | awk 'p{print;exit} $0=="--diffusion-model"{p=1}')
  _s=$(tr '\r' '\n' < "$_l" | awk '
    /encode_prompt completed in/ {enc=1}
    /sampling started/ {ss=1; kind=""; k=""; nn=""; if (match($0,/steps=[0-9]+/)) steps=substr($0,RSTART+6,RLENGTH-6)}
    /sample completed in/ {sd=1}
    /vae_decode completed/ {vd=1}
    /loading [0-9]+\/[0-9]+ tensors from/ {lf=$0; sub(/.* tensors from /,"",lf); sub(/ ---.*/,"",lf); n=split(lf,a,"/"); lf=a[n]; lc=0}
    /loading tensors completed/ {lc=1}
    /\| *[0-9]+\/[0-9]+ - / {x=$0; sub(/.*\| */,"",x); split(x,b," "); split(b[1],c,"/"); k=c[1]; nn=c[2]; kind=(x ~ /s\/it|it\/s/) ? "step" : "load"}
    END {printf "%d|%d|%d|%d|%s|%s|%s|%s|%s|%d", enc, ss, sd, vd, steps, kind, k, nn, lf, lc}')
  echo "sdjob_$_p=${_m##*/}|$(ps -o etimes= -p $_p | tr -d ' ')|$_l|$_s"
done
# Which program receives the most: per process, the bytes its open TCP
# connections have received (the server turns two probes into a rate).
ss -tnpiH state established 2>/dev/null | awk '
  /users:\(\(/ { u=$0; sub(/.*users:\(\("/,"",u); split(u,a,"\""); nm=a[1]; pid=u; sub(/.*pid=/,"",pid); sub(/[^0-9].*/,"",pid); next }
  /bytes_received:/ { b=$0; sub(/.*bytes_received:/,"",b); sub(/ .*/,"",b); if(pid!=""){ r[pid]+=b; nmof[pid]=nm }; pid="" }
  END { for(p in r) if(r[p]>1048576) print "rxproc_" p "=" nmof[p] "|" r[p] }'
echo "cpu_model=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | sed 's/^ *//')"
echo "ncpu=$(nproc)"
echo "load=$(cut -d' ' -f1 /proc/loadavg)"
echo "uptime=$(cut -d. -f1 /proc/uptime)"
# Are the monitors lit? Every connected DRM connector carries its own DPMS
# state, and the compositor's blanking lands here, so this reads the truth
# whoever turned them off — the dashboard, the screen locker, or a key press
# at the desk. Filter on `status` only, NOT on `enabled`: blanking disables
# the CRTC, so a blanked display reports enabled=disabled and would vanish
# from the count entirely. (Writeback-1 is a virtual connector: status=unknown,
# so it drops out on its own.)
_mon_on=0; _mon_off=0
for c in /sys/class/drm/card*-*/; do
  [ "$(cat "$c/status" 2>/dev/null)" = connected ] || continue
  case "$(cat "$c/dpms" 2>/dev/null)" in
    On) _mon_on=$((_mon_on+1)) ;;
    Off) _mon_off=$((_mon_off+1)) ;;
  esac
done
echo "mon_on=$_mon_on"
echo "mon_off=$_mon_off"
# Lighting preset last applied by rgb-apply on the PC. There is no read-back
# path in OpenRGB's CLI, so the PC records what it set and re-applies it after
# a reboot or resume — which makes this file the honest answer to "what are the
# lights doing", not a guess the dashboard keeps to itself.
echo "rgb=$(cat /var/lib/hermes-rgb/state 2>/dev/null)"
[ -x /usr/local/bin/rgb-apply ] && echo "rgb_avail=1" || echo "rgb_avail=0"
echo "rgb_auto=$(systemctl is-active rgb-auto 2>/dev/null)"
# Which engine holds the GPU, Strata or H3 (and Strata's live state).
# llm-engine lives on the PC (pc-setup/), so service names, Strata's address
# and its API key stay there; absent, the engine card simply does not render.
_eng=
[ -x /usr/local/bin/llm-engine ] && _eng=$(/usr/local/bin/llm-engine probe 2>/dev/null)
[ -n "$_eng" ] && printf '%s\n' "$_eng"
"""

# The same box may be booted into Windows. Windows needs a completely different
# probe (no /sys, no /proc, no journald), but it must emit the SAME keys in the
# SAME units so the rest of the dashboard does not care which OS answered:
#   vram_* bytes · mem_* kB · *_temp millidegrees · cpu_freq kHz
#   cpu_stat "cpu user nice system idle ..." in 1/100s jiffies
# Temps/fan/power are absent: Windows exposes no vendor-neutral sensor API, so
# those keys are simply omitted and the UI already renders them as "-".
WIN_USER = os.environ.get("HERMES_WIN_SSH_USER", "user")

PROBE_WIN = r"""
$ErrorActionPreference='SilentlyContinue'; $ProgressPreference='SilentlyContinue'
# One Get-Counter call for all four counters: every call samples for about a
# second, so separate calls would add up. The samples are told apart by path.
$cs = (Get-Counter -Counter @('\GPU Engine(*)\Utilization Percentage',
                              '\GPU Process Memory(*)\Dedicated Usage',
                              '\Memory\Available KBytes',
                              '\Processor Information(_Total)\% Processor Performance') -EA 0).CounterSamples
# Count only render/compute engines. Summing every engine double-counts and a
# video-decode engine alone was reading 52% while the GPU was otherwise idle.
$gs = $cs | Where-Object { $_.Path -match '\\gpu engine\(' -and $_.InstanceName -match 'engtype_(3D|Compute)' }
if($gs){ "gpu_busy=$([math]::Min(100,[math]::Round(($gs | Measure-Object CookedValue -Sum).Sum,0)))" }
$vm = $cs | Where-Object { $_.Path -match '\\gpu process memory\(' }
if($vm){ "vram_used=$([int64](($vm | Measure-Object CookedValue -Sum).Sum))" }
$ma = $cs | Where-Object { $_.Path -match '\\memory\\available kbytes$' } | Select-Object -First 1
$pf = $cs | Where-Object { $_.Path -match '\\% processor performance$' } | Select-Object -First 1
$vt = 0
Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}' -EA 0 |
  ForEach-Object { $q = (Get-ItemProperty $_.PSPath -EA 0).'HardwareInformation.qwMemorySize'
                   if($q -and $q -gt $vt){ $vt = [int64]$q } }
if($vt){ "vram_total=$vt" }
$os = Get-CimInstance Win32_OperatingSystem
"mem_total=$($os.TotalVisibleMemorySize)"
# Available KBytes counts the standby cache as free, like Linux MemAvailable;
# FreePhysicalMemory does not, and made Windows look nearly full.
if($ma){ "mem_avail=$([int64]$ma.CookedValue)" } else { "mem_avail=$($os.FreePhysicalMemory)" }
# Cumulative 100ns counters -> /proc/stat jiffies, so the existing delta maths works.
$c = Get-CimInstance Win32_PerfRawData_PerfOS_Processor -Filter "Name='_Total'"
if($c){ "cpu_stat=cpu $([int64]($c.PercentUserTime/100000)) 0 $([int64]($c.PercentPrivilegedTime/100000)) $([int64]($c.PercentIdleTime/100000)) 0 0 0" }
$p = Get-CimInstance Win32_Processor | Select-Object -First 1
"cpu_model=$($p.Name)"
"ncpu=$($p.NumberOfLogicalProcessors)"
# CurrentClockSpeed is a static value on most boards; % Processor Performance
# is the live share of the base clock (above 100 while boosting).
if($pf -and $p.MaxClockSpeed){ "cpu_freq=$([int64]($p.MaxClockSpeed * $pf.CookedValue / 100 * 1000))" }
"uptime=$([int]((Get-Date) - $os.LastBootUpTime).TotalSeconds)"
# No load: Windows has no load average (queue length is not one), so the UI shows "-".
"""


def _win_cmd(ps):
    """Windows commands go over ssh base64-encoded.

    The remote default shell is PowerShell, and passing a multi-line script as a
    plain ssh argument gets mangled by two layers of quoting (and by any
    non-ASCII character, which silently truncates the script). -EncodedCommand
    takes UTF-16LE base64 and sidesteps all of it.
    """
    return "powershell -NoProfile -EncodedCommand " + base64.b64encode(
        ps.encode("utf-16-le")).decode()

def _last_line(text, default="command failed"):
    """The last non-empty line of ssh's output (where the real error is), capped."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return (lines[-1].strip() if lines else default)[:160]


def _ssh_action(target, remote, marker, done, timeout):
    """Run one remote command for a button. Returns (ok, message).

    ok needs both exit status 0 and the marker word on stdout: several remote
    commands background their real work, so a bare exit 0 proves too little.
    """
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, target, remote],
                           capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)[:160]
    if r.returncode == 0 and marker in r.stdout:
        return True, done
    return False, _last_line(r.stderr or r.stdout)


def _magic(mac):
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "").replace("-", "")) * 16


def on_home_lan():
    """True when this Mac shares the PC's LAN, so it can broadcast directly."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((LAN_PREFIX + "1", 80))   # no traffic, just picks a route
        ip = s.getsockname()[0]
        s.close()
        return ip.startswith(LAN_PREFIX)
    except OSError:
        return False


def wake_direct():
    """Broadcast the magic packet from this machine. Home network only."""
    pkt, sent = _magic(MAC), []
    for target in (LAN_BCAST, "255.255.255.255"):
        for port in (9, 7):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.settimeout(2)
                s.sendto(pkt, (target, port))
                s.close()
                sent.append("%s:%d" % (target, port))
            except OSError:
                pass
    return sent


def wake_via_relay_dashboard():
    """Ask the LAN-side dashboard to broadcast for us. Returns (ok, message)."""
    if not RELAY_URL:
        return False, "no relay url configured"
    try:
        req = urllib.request.Request(RELAY_URL, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.load(r)
        if d.get("ok"):
            return True, "relayed via %s" % urllib.parse.urlsplit(RELAY_URL).hostname
        return False, str(d.get("message") or "relay refused")[:160]
    except Exception as e:
        return False, str(e)[:160]


def wake_relay():
    """Have a tailnet host that sits on the PC's LAN emit the packet."""
    if not RELAY_HOST:
        return False, "no relay ssh host configured (HERMES_RELAY_SSH_HOST)"
    snippet = (
        "import socket;"
        "p=b'\\xff'*6+bytes.fromhex('%s')*16;"
        "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);"
        "s.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1);"
        "s.sendto(p,('%s',9));s.sendto(p,('255.255.255.255',9));"
        "print('sent')"
    ) % (MAC.replace(":", ""), LAN_BCAST)
    return _ssh_action(RELAY_HOST, 'python3 -c "%s"' % snippet, "sent",
                       "relayed via %s" % RELAY_HOST, 15)


def wake():
    """Direct broadcast when home, relay when away. Returns (ok, message)."""
    if on_home_lan():
        sent = wake_direct()
        if sent:
            return True, "magic packet broadcast on the local network"
        return False, "could not open a broadcast socket"
    ok, msg = wake_via_relay_dashboard()
    if ok:
        return True, msg
    ok2, msg2 = wake_relay()
    if ok2:
        return True, msg2
    return False, "away from home and both relays failed: %s / %s" % (msg, msg2)


# Blanking the monitors is a DPMS change inside whatever compositor owns the
# seat, so it cannot be done by writing sysfs over ssh: the running KMS master
# (here plasmalogin's KWin on the greeter session) owns the connectors and
# overrides anything written behind its back. So find seat0's active session,
# then speak to that session as its own user. Reading the state back IS a plain
# sysfs read, which is why the probe gets a live indicator for free.
#
# The session is resolved on every call rather than baked in: the active
# session is the greeter while nobody is logged in and the desktop user's
# afterwards, and each has its own uid and wayland socket.
DISPLAY_SH = r"""
act=__ACT__
sess=$(loginctl show-seat seat0 -p ActiveSession --value 2>/dev/null)
[ -n "$sess" ] || sess=$(loginctl list-sessions --no-legend 2>/dev/null | awk '$4=="seat0"{print $1;exit}')
[ -n "$sess" ] || { echo "no graphical session on seat0" >&2; exit 1; }
uid=$(loginctl show-session "$sess" -p User --value)
usr=$(loginctl show-session "$sess" -p Name --value)
typ=$(loginctl show-session "$sess" -p Type --value)
rt=/run/user/$uid
# Hyprland (CachyOS since 12.2026): its own dispatcher; any key press or mouse move wakes the screens again
his=$(ls -t "$rt/hypr" 2>/dev/null | head -1)
if [ -n "$his" ] && [ -S "$rt/hypr/$his/.socket.sock" ]; then
  [ "$act" = off ] && hy=disable || hy=enable
  runuser -u "$usr" -- env XDG_RUNTIME_DIR="$rt" HYPRLAND_INSTANCE_SIGNATURE="$his" \
      hyprctl dispatch "hl.dsp.dpms({ action = \"$hy\" })" 2>&1 | grep -q '^ok' \
    || { echo "hyprctl dpms $hy failed in session $sess" >&2; exit 1; }
elif [ "$typ" = wayland ]; then
  wd=$(ls "$rt" 2>/dev/null | grep -m1 '^wayland-[0-9]*$')
  [ -n "$wd" ] || { echo "session $sess has no wayland socket" >&2; exit 1; }
  runuser -u "$usr" -- env XDG_RUNTIME_DIR="$rt" WAYLAND_DISPLAY="$wd" \
      kscreen-doctor --dpms $act >/dev/null 2>&1 \
    || { echo "kscreen-doctor --dpms $act failed in session $sess" >&2; exit 1; }
else
  dsp=$(loginctl show-session "$sess" -p Display --value); [ -n "$dsp" ] || dsp=:0
  xa=$(ls "$rt"/xauth* 2>/dev/null | head -1)
  runuser -u "$usr" -- env DISPLAY="$dsp" XAUTHORITY="$xa" xset dpms force $act >/dev/null 2>&1 \
    || { echo "xset dpms force $act failed on $dsp" >&2; exit 1; }
fi
echo queued
"""


def display_action(action):
    """Blank or unblank the PC's monitors. Returns (ok, message).

    Unlike suspend this leaves the machine fully awake and on the network: it
    only stops the panels drawing, which is where nearly all of the idle wattage
    of a desk setup actually goes. Any key press or mouse move at the PC wakes
    them again, and the indicator follows that because it is read from sysfs.
    """
    if action not in ("on", "off"):
        return False, "unknown action"
    if pc_os() == "windows":
        # An ssh session on Windows lands outside the interactive desktop, so
        # the SC_MONITORPOWER broadcast never reaches the session that owns the
        # displays. Nothing to do short of a helper task running as the logged-in
        # user, so say so rather than failing cryptically.
        return False, ("monitor control is Linux-only — an ssh session on Windows "
                       "cannot reach the desktop that owns the displays")
    return _ssh_action("root@" + HOST, DISPLAY_SH.replace("__ACT__", action), "queued",
                       ("monitors off — the PC stays awake and online; a key press "
                        "or mouse move at the PC brings them back"
                        if action == "off" else "monitors on"), 20)


RGB_COLORS = ("red", "purple", "blue", "green", "off")


def rgb_action(color):
    """Set the PC's RGB lighting to a preset, or switch it off.

    The work is done by `rgb-apply` on the PC rather than by a command composed
    here, because it needs OpenRGB's server: a bare `openrgb` call re-detects
    every controller first and takes ~22s, against well under a second through
    the running server. That script also records what it applied and re-applies
    it after a reboot or a resume, which is what makes the indicator truthful.
    """
    if color not in RGB_COLORS:
        return False, "unknown colour"
    if pc_os() == "windows":
        return False, "RGB control is Linux-only — OpenRGB is set up on the Linux side"
    # Picking a colour by hand ends the automatic mode. Leaving both on would
    # mean the daemon silently reverting the choice at the next load
    # transition, which reads as the button not working.
    return _ssh_action("root@" + HOST,
                       "systemctl disable --now rgb-auto >/dev/null 2>&1; "
                       "/usr/local/bin/rgb-apply " + color, "ok",
                       "lights off" if color == "off" else "lights set to " + color, 30)


def rgb_auto_action(on):
    """Enable or disable the PC's load-following lighting daemon.

    The loop lives on the PC rather than in this poller so that it keeps
    working with no dashboard attached — a container rebuild or a zimaos reboot
    must not leave the lighting frozen — and `enable` makes it survive a reboot
    of the PC too. The dashboard only flips the switch and reports its state.
    """
    if pc_os() == "windows":
        return False, "automatic lighting is Linux-only"
    cmd = ("systemctl enable --now rgb-auto" if on
           else "systemctl disable --now rgb-auto")
    return _ssh_action("root@" + HOST, cmd + " && echo queued", "queued",
                       ("lighting now follows the load — red while working, "
                        "green when idle" if on else
                        "automatic lighting off — the colour stays where it is"), 30)


# Dark mode: monitors and LEDs off together while the PC keeps working (a render, a download, Strata). The
# lighting it switched off is remembered here, so leaving dark mode brings back exactly what was on before.
DARK_FILE = os.environ.get("HERMES_DARK_FILE",
                           "/data/dark.json" if os.path.isdir("/data") else os.path.expanduser("~/.hermes-dashboard/dark.json"))


def dark_state(s):
    """True when the screens are off and the lights are off (or the PC has no lights), False otherwise, None unknown."""
    if not s or s.get("monitors") is None:
        return None
    return s.get("monitors") == "off" and s.get("rgb") in ("off", None)


def dark_action(on):
    """Everything looks off but keeps working (on), or back to how it was (off). Returns (ok, message)."""
    if pc_os() == "windows":
        return False, "dark mode is Linux-only"
    s = _snap()
    if on:
        prev = {"rgb": s.get("rgb"), "rgb_auto": bool(s.get("rgb_auto"))}
        if prev["rgb"] not in (None, "off") or prev["rgb_auto"]:     # keep what was on, not an earlier dark mode's "off"
            try:
                os.makedirs(os.path.dirname(DARK_FILE), exist_ok=True)
                with open(DARK_FILE, "w") as fh:
                    json.dump(prev, fh)
            except OSError:
                pass
        ok_l, msg_l = rgb_action("off") if s.get("rgb") is not None else (True, "")
        ok_m, msg_m = display_action("off")
        if ok_l and ok_m:
            return True, "dark mode on — screens and lights off, the PC keeps working; a key press at the PC wakes the screens"
        return False, "; ".join(m for m in (msg_l if not ok_l else "", msg_m if not ok_m else "") if m)
    ok_m, msg_m = display_action("on")
    try:
        with open(DARK_FILE) as fh:
            prev = json.load(fh)
    except (OSError, ValueError):
        prev = {}
    if prev.get("rgb_auto"):
        ok_l, msg_l = rgb_auto_action(True)
    elif prev.get("rgb") not in (None, "off"):
        ok_l, msg_l = rgb_action(prev["rgb"])
    else:
        ok_l, msg_l = True, ""
    if ok_l and ok_m:
        return True, "dark mode off — screens on" + (", lights back as before" if prev else "")
    return False, "; ".join(m for m in (msg_l if not ok_l else "", msg_m if not ok_m else "") if m)


ENGINES = ("off", "strata")   # Ollama removed 02.12.2026; "off" frees the GPU
STRATA_MODELS = {
    "qwen3.8-flash-next-q2_0": {"variant": "q2_0", "label": "Strata Q2_0", "probe": "strata_installed_q2_0"},
    "qwen3.8-flash-next-coder-iq1_m": {"variant": "coder-iq1_m", "label": "Strata Coder IQ1_M", "probe": "strata_installed_coder_iq1_m"},
    "hy4-flash-sq-64": {"variant": "hy4-flash-sq-64", "label": "Hy4-Flash SQ-64", "probe": "strata_installed_hy4_flash_sq_64"},
}


def strata_models(pc):
    return [{"id": name, "object": "model", "engine": "strata", "label": model["label"]}
            for name, model in STRATA_MODELS.items() if (pc or {}).get(model["probe"]) == "1"]


def engine_action(engine, model=""):
    """Start Strata on the GPU, or switch it off ("off") to free the card.

    Strata needs the whole card. `llm-engine` on the PC does
    the switch (stop one, start the other); the dashboard only names the target.
    Starting Strata returns at once, but the model then takes ~80 s to load —
    the probe reports that as "loading", so the card says so honestly.
    """
    if engine not in ENGINES:
        return False, "unknown engine"
    if not isinstance(model, str) or (model and (engine != "strata" or model not in STRATA_MODELS)):
        return False, "unknown Strata model"
    if pc_os() == "windows":
        return False, "the engine switch is Linux-only"
    return _ssh_action("root@" + HOST,
                       "/usr/local/bin/llm-engine " + engine + (" " + STRATA_MODELS[model]["variant"] if model else ""),
                       "ok", ("Strata is loading — about 80 s until it answers"
                              if engine == "strata" else "Strata stopped — the GPU is free"), 90)


def power_action(action):
    """Suspend or power off the PC. Returns (ok, message).

    The command is detached with a short delay so sshd can close the session
    cleanly before the machine goes down — otherwise ssh returns an error even
    though the action succeeded.
    """
    if action == "suspend":
        done = "suspending — wake should bring it back"
    elif action == "poweroff":
        done = "powering off"
    else:
        return False, "unknown action"

    if pc_os() == "windows":
        # SetSuspendState(bHibernate=0) is a real S3 sleep, and it BLOCKS, so it
        # is launched detached or ssh never gets its reply. shutdown /t 5 already
        # returns immediately. Both print "queued" to match the Linux contract.
        if action == "suspend":
            ps = ("Start-Process -WindowStyle Hidden rundll32.exe "
                  "-ArgumentList 'powrprof.dll,SetSuspendState','0,1,0'; 'queued'")
        else:
            ps = "shutdown /s /t 5 | Out-Null; 'queued'"
        target, remote = WIN_USER + "@" + HOST, _win_cmd(ps)
    elif action == "suspend" and (_snap().get("engine") or {}).get("active") == "strata":
        # A suspend with Strata loaded does not resume (the PC hangs and needs a
        # power cycle); strata-awake blocks it anyway. Say why instead of failing.
        return False, ("Strata is running, and the PC cannot sleep with it loaded. "
                       "Switch the engine off first, then Suspend.")
    else:
        cmd = "systemctl suspend" if action == "suspend" else "systemctl poweroff"
        target = "root@" + HOST
        remote = "nohup sh -c 'sleep 1; %s' >/dev/null 2>&1 & echo queued" % cmd
    return _ssh_action(target, remote, "queued", done, 15)


# --- choosing the OS ------------------------------------------------------------
# The PC dual-boots, and the dashboard can pick which OS it comes up in, also
# from away: while it runs, the running OS sets a one-time boot entry and
# restarts; while it sleeps or is off, it is woken first (into whatever it was
# or its default) and then restarted into the chosen one.
#
# The one-time entry is UEFI BootNext, not GRUB's grub-reboot: /boot lives on
# btrfs, which GRUB cannot write, so its next_entry would never be cleared and
# every later boot would land in the other OS too. The firmware clears BootNext
# itself after one boot, so the worst a failed switch costs is one wrong boot.
# Linux sets it with efibootmgr -n, Windows with bcdedit {fwbootmgr} bootsequence.
OS_CHOICES = ("linux", "windows")
WIN_EFI_LABEL = os.environ.get("HERMES_WIN_EFI_LABEL", "Windows Boot Manager")
LINUX_EFI_LABEL = os.environ.get("HERMES_LINUX_EFI_LABEL", "CachyOS")
BOOT_WAKE_S = 180      # from the magic packet until either OS answers ssh
BOOT_SWITCH_S = 300    # from the restart until the chosen OS answers ssh

# Run on Linux as root: find the firmware entry by its label, arm BootNext,
# read it back, then restart detached (same reason as power_action).
REBOOT_LINUX_SH = r"""want=__LABEL__
n=$(efibootmgr | grep -F "* $want" | head -n1 | cut -c5-8)
[ -n "$n" ] || { echo "no firmware boot entry called $want"; exit 1; }
efibootmgr -q -n "$n" || { echo "efibootmgr could not set BootNext"; exit 1; }
efibootmgr | grep -q "^BootNext: $n" || { echo "BootNext did not stick"; exit 1; }
nohup sh -c 'sleep 1; systemctl reboot' >/dev/null 2>&1 &
echo queued
"""

# Run on Windows: {bootmgr} is the Windows Boot Manager's fixed name; any other
# OS is found by its label in the firmware list. bcdedit's field names are
# localised, so the block is matched on the label and the GUID pulled out of it.
REBOOT_WIN_PS = r"""$ErrorActionPreference = 'Stop'
$want = '__LABEL__'
if ($want -eq '{bootmgr}') { $id = '{bootmgr}' } else {
  $blocks = ((bcdedit /enum firmware) -join "`n") -split "`n\s*`n"
  $b = $blocks | Where-Object { $_ -match [regex]::Escape($want) } | Select-Object -First 1
  if (-not $b) { "no firmware boot entry called $want"; exit 1 }
  $id = [regex]::Match($b, '\{[0-9a-fA-F-]{36}\}').Value
  if (-not $id) { "no id for $want"; exit 1 }
}
$out = bcdedit /set '{fwbootmgr}' bootsequence $id 2>&1
if ($LASTEXITCODE -ne 0) { "bcdedit: $out"; exit 1 }
shutdown /r /t 5 | Out-Null
'queued'
"""

_boot = {"target": None, "phase": "idle", "message": "", "at": None}
_boot_lock = threading.Lock()


def reboot_into(target):
    """Restart the running OS into `target`. Returns (ok, message)."""
    current = pc_os()
    if current == "windows":
        label = "{bootmgr}" if target == "windows" else LINUX_EFI_LABEL
        ps = REBOOT_WIN_PS.replace("__LABEL__", label.replace("'", "''"))
        return _ssh_action(WIN_USER + "@" + HOST, _win_cmd(ps), "queued",
                           "restarting into %s" % target.capitalize(), 30)
    if current == "linux":
        label = WIN_EFI_LABEL if target == "windows" else LINUX_EFI_LABEL
        sh = REBOOT_LINUX_SH.replace("__LABEL__", shlex.quote(label))
        return _ssh_action("root@" + HOST, sh, "queued",
                           "restarting into %s" % target.capitalize(), 20)
    return False, "the PC is not answering"


def _seen_os():
    """The OS answering ssh right now, or None while the PC is unreachable."""
    s = _snap()
    return (s.get("pc") or {}).get("os") if s.get("host_stats") else None


def _boot_set(phase, message):
    with _boot_lock:
        _boot.update(phase=phase, message=message)


def _boot_wait(want, limit, every=None):
    """Wait until the answering OS satisfies want(os). `every` re-sends the
    magic packet that often (a sleeping NIC can miss the first one)."""
    end, last = time.time() + limit, time.time()
    while time.time() < end:
        mark_view()                     # keep the poller on its fast cadence
        os_ = _seen_os()
        if want(os_):
            return os_
        if every and time.time() - last > every:
            wake()
            last = time.time()
        time.sleep(2)
    return None


def _boot_job(target):
    name = target.capitalize()
    try:
        current = _seen_os()
        if current is None:
            _boot_set("waking", "waking the PC…")
            ok, msg = wake()
            if not ok:
                return _boot_set("failed", "could not wake the PC: " + msg)
            current = _boot_wait(lambda o: o is not None, BOOT_WAKE_S, every=30)
            if current is None:
                return _boot_set("failed", "woke it, but neither OS answered within %d s" % BOOT_WAKE_S)
        if current == target:
            return _boot_set("done", "%s is running" % name)
        _boot_set("restarting", "%s is up, restarting into %s…" % (current.capitalize(), name))
        ok, msg = reboot_into(target)
        if not ok:
            return _boot_set("failed", "could not restart: " + msg)
        if _boot_wait(lambda o: o == target, BOOT_SWITCH_S) is None:
            return _boot_set("failed", "%s did not answer within %d s of the restart" % (name, BOOT_SWITCH_S))
        _boot_set("done", "%s is running" % name)
    except Exception as e:              # never leave the job stuck at "running"
        traceback.print_exc(file=sys.stderr)
        _boot_set("failed", ("boot switch crashed: %s" % e)[:160])


def boot_action(target):
    """Start bringing the PC up in `target`. Returns (ok, message) at once;
    the job's progress is in snap["boot"]."""
    if target not in OS_CHOICES:
        return False, "unknown OS"
    with _boot_lock:
        if _boot["phase"] in ("waking", "restarting"):
            return False, "already switching to %s" % _boot["target"].capitalize()
        if _seen_os() == target:
            return True, "%s is already running" % target.capitalize()
        _boot.update(target=target, phase="waking" if _seen_os() is None else "restarting",
                     message="starting…", at=time.time())
    threading.Thread(target=_boot_job, args=(target,), daemon=True).start()
    return True, "switching to %s" % target.capitalize()


def boot_status():
    with _boot_lock:
        return dict(_boot)


_snapshot = {"ok": False, "stale": True, "error": "starting up"}
# Sparkline history for the page's Monitor while Strata is not the one answering
# (Strata keeps its own). Same series names as Strata's /metrics "history", plus
# the dashboard's own cards. While the PC is unreachable every series gets None,
# so a sleep shows as a gap rather than being squeezed out of the line.
_HIST_KEYS = ("gpu_util", "gpu_mem_used", "gpu_temp", "gpu_power", "cpu", "tok_s", "disk_read_mb",
              "gpu_pcie_rx_mb", "prefill_tok_s_mean",
              "total_watts", "cpu_temp", "ram_pct", "gpu_fan", "gpu_mem_temp", "net_rx", "net_tx")
# Per-card series (gpu0_util ... gpu3_power) for machines with several GPUs: the page draws one
# line per card in its own colour on the same graph. Always kept (None without the card), so every
# series stays the same length as the others.
_GPU_SERIES = ("util", "mem_used", "temp", "power")
_MAX_GPUS = 4
_HIST_KEYS += tuple("gpu%d_%s" % (i, k) for i in range(_MAX_GPUS) for k in _GPU_SERIES)
_hist = {k: [] for k in _HIST_KEYS}
_hist_lock = threading.Lock()
_agent = {"ok": None, "at": 0.0}

# When a page last asked for live data (/api/stats, /metrics, /api/models or a
# button). The poller slows down after IDLE_AFTER seconds without one; the
# event wakes it (and the state.db syncer) as soon as somebody looks again.
_last_view = time.time()
_view_event = threading.Event()
_sync_event = threading.Event()


def mark_view():
    global _last_view
    was_idle = viewer_idle()
    _last_view = time.time()
    if was_idle:
        _view_event.set()
        _sync_event.set()


def viewer_idle(now=None):
    return (now or time.time()) - _last_view > IDLE_AFTER


def _num(d, key, scale=1):
    """A probe value as a number, or None when it is missing, empty or garbage.

    The probe prints `key=` with nothing after it whenever a sensor is absent,
    and the old `int(x or 0)` turned that into a confident 0 °C / 0 W. None
    lets the page say "–" instead. Floats ("12.5") are fine; scale divides.
    """
    v = (d or {}).get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        n = float(v) / scale
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return int(n) if scale == 1 and n.is_integer() else n


def probe_agent():
    """Is the Hermes agent's API server answering? Checked every 15 s at most."""
    if not os.environ.get("HERMES_AGENT_URL"):
        return None
    if time.time() - _agent["at"] < 15:
        return _agent["ok"]
    _agent["at"] = time.time()
    try:
        with urllib.request.urlopen(os.environ["HERMES_AGENT_URL"].rstrip("/") + "/health", timeout=4) as r:
            _agent["ok"] = r.status == 200
    except Exception:
        _agent["ok"] = False
    return _agent["ok"]
_lock = threading.Lock()


# Which OS answered last. The box dual-boots, so this flips at runtime; we try
# the remembered one first and fall back to the other, which means a reboot into
# the other OS costs one wasted ssh attempt and then self-heals. No config.
_os_kind = None

# ssh errors that mean "the machine is not there", as opposed to "the machine
# answered but this login is wrong" (which is what the other OS looks like).
_UNREACHABLE = ("timed out", "no route to host", "network is unreachable", "host is down", "could not resolve")


def pc_os():
    """Last known OS of the PC: 'linux', 'windows', or None if never reached."""
    return _os_kind


def _probe_kind(kind):
    """One probe attempt. Returns (dict or None, unreachable)."""
    if kind == "windows":
        target, cmd, tmo = WIN_USER + "@" + HOST, _win_cmd(PROBE_WIN), 25
    else:
        target, cmd, tmo = "root@" + HOST, PROBE, 12
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, target, cmd],
                           capture_output=True, text=True, timeout=tmo)
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    if r.returncode != 0:
        return None, any(m in (r.stderr or "").lower() for m in _UNREACHABLE)
    d = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    if d:
        d["_os"] = kind
    return d or None, False


def probe_pc():
    """Probe whichever OS the PC runs. A timeout or "no route" on the first try
    means the box is asleep or off, so the other OS is not tried as well: that
    would only stack a second timeout onto the same cycle. A login refusal is
    what the other OS looks like, and that one does fall through."""
    global _os_kind
    order = [_os_kind] if _os_kind else []
    order += [k for k in ("linux", "windows") if k not in order]
    for kind in order:
        d, unreachable = _probe_kind(kind)
        if d:
            _os_kind = kind
            return d
        if unreachable:
            break
    return None


def probe_tokens():
    if not os.path.exists(STATE_DB):
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % STATE_DB, uri=True, timeout=3)
        cur = con.cursor()
        tot = cur.execute("""
            SELECT COALESCE(SUM(api_call_count),0), COALESCE(SUM(input_tokens),0),
                   COALESCE(SUM(output_tokens),0), COALESCE(SUM(cache_read_tokens),0),
                   COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(reasoning_tokens),0),
                   COUNT(DISTINCT session_id)
            FROM session_model_usage""").fetchone()
        # The current session can span several rows (Hermes writes a new
        # session_model_usage row per segment / model switch), and some rows
        # carry first_seen == last_seen. Picking one row gave a partial count
        # and, on a zero-span row, a garbage tok/s. Aggregate the whole session
        # instead: real totals, and a true span from MIN/MAX of the timestamps.
        latest = cur.execute("""
            SELECT session_id FROM session_model_usage
            ORDER BY last_seen DESC LIMIT 1""").fetchone()
        cs = None
        if latest:
            sid = latest[0]
            cs = cur.execute("""
                SELECT session_id,
                       (SELECT model FROM session_model_usage
                        WHERE session_id = ? ORDER BY last_seen DESC LIMIT 1),
                       COALESCE(SUM(api_call_count), 0),
                       COALESCE(SUM(input_tokens), 0),
                       COALESCE(SUM(output_tokens), 0),
                       COALESCE(SUM(cache_read_tokens), 0),
                       MIN(first_seen), MAX(last_seen)
                FROM session_model_usage WHERE session_id = ?""",
                (sid, sid)).fetchone()
        models = cur.execute("""
            SELECT model, SUM(api_call_count), SUM(input_tokens),
                   SUM(output_tokens), SUM(cache_read_tokens)
            FROM session_model_usage GROUP BY model
            ORDER BY SUM(output_tokens) DESC LIMIT 8""").fetchall()
        con.close()
        return {"tot": tot, "cur": cs, "models": models}
    except sqlite3.Error:
        return None


# --- state.db sync ---------------------------------------------------------
# Hermes writes the token counts on the Mac. When the dashboard runs somewhere
# else (zimaos), pull them across on an interval.
#
# Only ONE table is ever read here - session_model_usage, ~100 rows - while the
# full state.db is tens of MB of messages and FTS indexes. So one ssh call asks
# the Mac for `.dump session_model_usage` (~70 KB of SQL, compressed on the
# wire), and the dump is replayed into a fresh local sqlite file. Same schema,
# so probe_tokens() reads it with no special case.
#
# The same call first prints the mtime:size of state.db and its -wal and stops
# there when they match the last copy: Hermes idle = no dump at all. .dump runs
# inside one read transaction, so it sees one consistent point in time; the
# result is landed via os.replace so a reader never observes a half file.
#
# When the Mac is asleep the sync simply fails and the previous copy stays put,
# so the panel keeps showing the last known numbers. STATE_SYNCED carries the
# age so the page can label them rather than passing them off as live.
STATE_SYNC_FROM = os.environ.get("HERMES_STATE_SYNC")      # user@host:/abs/path
STATE_SYNC_SECONDS = float(os.environ.get("HERMES_STATE_SYNC_SECONDS", "15"))
# Back-off interval: after a failure, and while nobody has the page open.
STATE_SYNC_SLOW_SECONDS = 60.0
STATE_SYNCED = {"at": None, "ok": False, "error": "not configured", "sig": None}

# Prints "SIG <mtime:size of db and -wal>", then either UNCHANGED or the dump.
# stat -c is GNU, stat -f is BSD/macOS (the Mac), so try one, then the other.
_SYNC_SH = r"""db=%(db)s
sig=$(for f in "$db" "$db-wal"; do [ -e "$f" ] && { stat -c '%%Y:%%s' "$f" 2>/dev/null || stat -f '%%m:%%z' "$f"; }; done | paste -s -d ' ' -)
echo "SIG $sig"
[ -n "$sig" ] && [ "$sig" = %(prev)s ] && { echo UNCHANGED; exit 0; }
sqlite3 -readonly "$db" ".dump session_model_usage"
"""


def sync_state_db():
    """Refresh the local copy of the Mac's token table. Returns (ok, error)."""
    if not STATE_SYNC_FROM or ":" not in STATE_SYNC_FROM:
        return False, "not configured"
    remote_host, _, remote_path = STATE_SYNC_FROM.partition(":")
    # A missing local copy (fresh container) must not be skipped as "unchanged".
    prev = STATE_SYNCED.get("sig") if os.path.exists(STATE_DB) else None
    cmd = _SYNC_SH % {"db": shlex.quote(remote_path), "prev": shlex.quote(prev or "-")}
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, "-o", "Compression=yes", remote_host, cmd],
                           capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)[:160]
    head, _, dump = r.stdout.partition("\n")
    if r.returncode != 0 or not head.startswith("SIG "):
        return False, _last_line(r.stderr, "export failed")
    sig = head[4:].strip()
    if dump.startswith("UNCHANGED"):
        return True, None
    if "CREATE TABLE session_model_usage" not in dump:
        return False, _last_line(r.stderr, "no session_model_usage table in the dump")
    tmp = STATE_DB + ".part"
    try:
        os.makedirs(os.path.dirname(STATE_DB) or ".", exist_ok=True)
        if os.path.exists(tmp):
            os.remove(tmp)
        con = sqlite3.connect(tmp)
        try:
            con.executescript(dump)
        finally:
            con.close()
        os.replace(tmp, STATE_DB)
    except (OSError, sqlite3.Error) as e:
        return False, str(e)[:160]
    # The new file is self-contained. Any -wal/-shm left over from a previous
    # copy belongs to a different database now, and sqlite will happily read a
    # mismatched WAL and hand back stale or corrupt rows.
    for side in (STATE_DB + "-wal", STATE_DB + "-shm"):
        try:
            os.remove(side)
        except OSError:
            pass
    STATE_SYNCED["sig"] = sig
    return True, None


def state_syncer():
    """Background loop; no-op unless HERMES_STATE_SYNC is set."""
    if not STATE_SYNC_FROM:
        return
    while True:
        ok = False
        try:
            ok, err = sync_state_db()
            STATE_SYNCED.update(ok=ok, error=err)
            if ok:
                STATE_SYNCED["at"] = time.time()
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            STATE_SYNCED.update(ok=False, error=("sync crashed: %s" % e)[:160])
        slow = not ok or viewer_idle()
        _sync_event.wait(STATE_SYNC_SLOW_SECONDS if slow else STATE_SYNC_SECONDS)
        _sync_event.clear()


# --- turning probe output into numbers -------------------------------------

def _cpu_stat(pc):
    """(total, idle) jiffies from the probe's /proc/stat line, or None."""
    try:
        f = [int(x) for x in (pc.get("cpu_stat") or "").split()[1:]]
    except (TypeError, ValueError):
        return None
    if len(f) < 4:
        return None
    return sum(f), f[3] + (f[4] if len(f) > 4 else 0)


def cpu_deltas(prev, pc, now, max_gap):
    """CPU watts and busy % from two consecutive probes. Returns (watts, pct, state).

    Both figures are deltas of cumulative counters, so they are only honest when
    the two samples belong together. Start over (no figure this cycle) when the
    PC was unreachable, rebooted (uptime went down), switched OS (the Windows
    counters are a different scale), or when the gap is too long to mean "now".
    A negative energy delta is a counter wrap only if the old value sat near the
    top of the range; anything else is a reset and just re-seeds.
    """
    if not pc:
        return None, None, None
    ns = _num(pc, "now_ns")
    cur = {"os": pc.get("_os"), "uptime": _num(pc, "uptime"), "wall": now,
           "t": ns / 1e9 if ns else None, "energy": _num(pc, "cpu_energy"),
           "max": _num(pc, "cpu_energy_max"), "stat": _cpu_stat(pc),
           "net": (_num(pc, "net_rx"), _num(pc, "net_tx"))}
    if (prev is None or prev["os"] != cur["os"] or now - prev["wall"] > max_gap
            or (cur["uptime"] is not None and prev["uptime"] is not None
                and cur["uptime"] < prev["uptime"])):
        return None, None, cur
    watts = pct = None
    e, pe = cur["energy"], prev["energy"]
    if e is not None and pe is not None:
        # The PC's own clock read beside the counter, else this host's.
        dt = (cur["t"] - prev["t"]) if cur["t"] and prev["t"] else (now - prev["wall"])
        de = e - pe
        if de < 0:
            rng = cur["max"] or prev["max"]
            de = de + rng if rng and pe > 0.9 * rng else None
        if de is not None and dt > 0:
            watts = de / 1e6 / dt
    if cur["stat"] and prev["stat"]:
        dtot, didle = cur["stat"][0] - prev["stat"][0], cur["stat"][1] - prev["stat"][1]
        if dtot > 0:
            pct = max(0.0, min(100.0, 100.0 * (1 - didle / dtot)))
    return watts, pct, cur


def net_rates(prev, cur, max_gap):
    """(download, upload) in bytes/s between two cpu_deltas states, or (None, None).

    Same rules as the CPU figures: the two samples must belong together (same OS,
    no reboot, a short gap), and a counter that went down (a card reset) re-seeds.
    """
    if not prev or not cur or prev.get("os") != cur.get("os") or cur["wall"] - prev["wall"] > max_gap:
        return None, None
    if cur["uptime"] is not None and prev["uptime"] is not None and cur["uptime"] < prev["uptime"]:
        return None, None
    dt = (cur["t"] - prev["t"]) if cur["t"] and prev["t"] else (cur["wall"] - prev["wall"])
    if not dt or dt <= 0:
        return None, None
    out = []
    for a, b in zip(prev.get("net") or (None, None), cur.get("net") or (None, None)):
        out.append((b - a) / dt if a is not None and b is not None and b >= a else None)
    return tuple(out)


# --- picture benchmark gallery (Bench tab) ----------------------------------------
# A benchmark on the PC leaves <model>__<mode>[-a|-b].png and results.jsonl (one run per line) in one
# folder. The page lists them; pictures come over ssh, as a small JPEG for the grid (made on the PC,
# which has ImageMagick) or the PNG itself, and are kept on disk here by name and mtime.
BENCH_DIR = os.environ.get("HERMES_BENCH_DIR", "")
BENCH_CACHE = os.environ.get("HERMES_BENCH_CACHE",
                             "/data/bench-cache" if os.path.isdir("/data") else os.path.expanduser("~/.hermes-dashboard/bench-cache"))
_BENCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.png$")
_STEP_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
_bench_list = {"at": 0.0, "data": None}
_bench_lock = threading.Lock()


def bench_parse(out):
    """The listing ssh printed: 'name|mtime|size' lines, '---', results.jsonl, then the quality comparison:
    '===', its pictures, '---', compare.jsonl, and a last line 'compare_done=0|1'."""
    imgs, results, part = [], [], 0
    cimgs, cres, cdone = [], [], False
    simgs, sres, sdone = [], [], False
    for line in out.splitlines():
        if line == "===":
            part = 2
            continue
        if line == "@@@":
            part = 4
            continue
        if line == "---":
            part = {0: 1, 2: 3, 4: 5}.get(part, part)
            continue
        if line.startswith("compare_done="):
            cdone = line.endswith("1")
            continue
        if line.startswith("steps_done="):
            sdone = line.endswith("1")
            continue
        if part == 4:                       # steps/<model>/<file>.png|mtime
            n, _, rest = line.partition("|")
            t = rest.partition("|")[0]
            mdl, _, fn = n.partition("/")
            if _STEP_MODEL.match(mdl) and _BENCH_NAME.match(fn) and t.isdigit():
                simgs.append({"model": mdl, "name": fn, "mtime": int(t)})
            continue
        if part == 5:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                sres.append(r)
            continue
        if part == 2:
            n, _, rest = line.partition("|")
            t, _, size = rest.partition("|")
            if _BENCH_NAME.match(n) and t.isdigit():
                cimgs.append({"name": n, "mtime": int(t)})
            continue
        if part == 3:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                cres.append(r)
            continue
        if part == 0:
            n, _, rest = line.partition("|")
            t, _, size = rest.partition("|")
            if _BENCH_NAME.match(n) and t.isdigit():
                imgs.append({"name": n, "mtime": int(t), "size": int(size) if size.isdigit() else None})
        elif line.strip():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                results.append(r)
    imgs.sort(key=lambda i: i["name"])
    return {"enabled": True, "online": True, "images": imgs, "results": results,
            "compare": {"images": cimgs, "results": cres, "done": cdone},
            "steps": {"images": sorted(simgs, key=lambda i: (i["model"], i["name"])), "results": sres, "done": sdone}}


def bench_list():
    if not BENCH_DIR:
        return {"enabled": False}
    with _bench_lock:
        if _bench_list["data"] is not None and time.time() - _bench_list["at"] < 8:
            return _bench_list["data"]
        d = shlex.quote(BENCH_DIR)
        cmd = ("cd %s 2>/dev/null || exit 0; for f in *.png; do [ -f \"$f\" ] && stat -c '%%n|%%Y|%%s' \"$f\"; done; "
               "echo ---; cat results.jsonl 2>/dev/null; echo ===; "
               "for f in compare/*.png; do [ -f \"$f\" ] && stat -c '%%n|%%Y|%%s' \"$f\" | sed 's|^compare/||'; done; "
               "echo ---; cat compare/compare.jsonl 2>/dev/null; "
               "tail -q -n 3 compare-run.log compare/compare-run.log 2>/dev/null | grep -q COMPARE_DONE && echo compare_done=1; "
               "echo @@@; for f in steps/*/*.png; do [ -f \"$f\" ] && stat -c '%%n|%%Y' \"$f\" | sed 's|^steps/||'; done; "
               "echo ---; cat steps/steps.jsonl 2>/dev/null; "
               "tail -q -n 3 steps-run.log steps/steps-run.log 2>/dev/null | grep -q STEPS_DONE && echo steps_done=1; true") % d
        try:
            r = subprocess.run(["ssh", *SSH_OPTS, "root@" + HOST, cmd], capture_output=True, text=True, timeout=15)
            data = bench_parse(r.stdout) if r.returncode == 0 else {"enabled": True, "online": False}
        except (subprocess.TimeoutExpired, OSError):
            data = {"enabled": True, "online": False}
        _bench_list.update(at=time.time(), data=data)
        return data


def bench_image(name, mtime, thumb, folder=None):
    """(bytes, content type) of one benchmark (or, with folder, made) picture, or None."""
    folder = BENCH_DIR if folder is None else folder      # "" = that kind is not set up here
    if not folder or not _BENCH_NAME.match(name or "") or not str(mtime).isdigit():
        return None
    kind = "thumb" if thumb else "full"
    prefix = ("" if folder == BENCH_DIR else "pic-" if folder == PIC_DIR
              else "step-%s-" % os.path.basename(folder) if os.path.basename(os.path.dirname(folder)) == "steps" else "cmp-")
    path = os.path.join(BENCH_CACHE, "%s%s-%s-%s" % (prefix, kind, mtime,
                                                      name[:-4] + (".jpg" if thumb else ".png")))
    ctype = "image/jpeg" if thumb else "image/png"
    live = ".preview." in name            # rewritten after every step: fetch fresh, keep no copy
    if not live:
        try:
            with open(path, "rb") as fh:
                return fh.read(), ctype
        except OSError:
            pass
    src = shlex.quote(os.path.join(folder, name))
    cmd = ("magick %s -resize 512x512 -strip -quality 82 jpg:-" % src) if thumb else ("cat %s" % src)
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, "root@" + HOST, cmd], capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    if live:
        return r.stdout, ctype
    try:
        os.makedirs(BENCH_CACHE, exist_ok=True)
        with open(path + ".tmp", "wb") as fh:
            fh.write(r.stdout)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    return r.stdout, ctype


# --- making pictures (pc-setup/picgen on the PC) -------------------------------------
PIC_DIR = os.environ.get("HERMES_PIC_DIR", "")      # picgen's output folder; empty = no picture maker
_pic_cache = {"at": 0.0, "data": None}


def _picgen(args, timeout=20):
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, "root@" + HOST, "/usr/local/bin/picgen " + args],
                           capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return r.stdout if r.returncode == 0 else None


def pic_state(fresh=False):
    if not PIC_DIR:
        return {"enabled": False}
    if not fresh and _pic_cache["data"] is not None and time.time() - _pic_cache["at"] < 1.5:
        return _pic_cache["data"]
    out = _picgen("models; echo; echo ---; /usr/local/bin/picgen list")
    data = {"enabled": True, "online": False}
    if out:
        a, _, b = out.partition("\n---\n")
        try:
            data = dict(json.loads(b), models=json.loads(a), enabled=True, online=True)
        except ValueError:
            pass
    _pic_cache.update(at=time.time(), data=data)
    return data


def pic_start(req):
    if not PIC_DIR:
        return {"ok": False, "error": "Not set up here."}
    keep = {k: req.get(k) for k in ("model", "prompt", "seed", "w", "h", "ref", "sharp") if k in req}
    b64 = base64.b64encode(json.dumps(keep).encode()).decode()
    out = _picgen("start " + shlex.quote(b64), timeout=40)
    _pic_cache["data"] = None
    try:
        return json.loads(out) if out else {"ok": False, "error": "The PC did not answer. Is it asleep?"}
    except ValueError:
        return {"ok": False, "error": "Unexpected answer from the PC."}


def pic_cancel(job_id):
    if not PIC_DIR or not re.match(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$", str(job_id or "")):
        return {"ok": False}
    _picgen("cancel " + job_id)
    _pic_cache["data"] = None
    return {"ok": True}


# --- pictures in progress (sd-cli) --------------------------------------------------
_SD_MODELS = (("z_image", "Z-Image Turbo", "z-image"), ("flux3", "Flux-3 Klein", "flux3"),
              ("minimax_h3_image_pruned-Q4", "MiniMax H3 (Q4)", "h3-q4"), ("minimax_h3_image_pruned-Q8", "MiniMax H3 (Q8)", "h3-q8"),
              ("qwen-image-edit", "Qwen Image Edit", "qwen-edit"))
# How long the text encoder took in the benchmark, when the benchmark has no number yet
_SD_ENCODE_S = {"z-image": 3, "flux3": 10, "h3-q4": 42, "h3-q8": 42, "qwen-edit": 15}


def _sd_encode_expected(key):
    """Typical text-encoder seconds for a model: the benchmark's median, else a fixed guess."""
    d = _bench_list.get("data") or {}
    vals = sorted(r["encode_s"] for r in (d.get("results") or [])
                  if r.get("model") == key and r.get("rc") == 0 and isinstance(r.get("encode_s"), (int, float)))
    return vals[len(vals) // 2] if vals else _SD_ENCODE_S.get(key, 15)


def sd_jobs(pc):
    """Pictures being drawn right now, each with a text-encoder and an image bar (0-100) and a note."""
    out = []
    for k, v in pc.items():
        if not k.startswith("sdjob_"):
            continue
        f = v.split("|")
        if len(f) < 13:
            continue
        model, secs, log = f[0], f[1], f[2]
        enc, ss, sd, vd = (x == "1" for x in f[3:7])
        steps, kind, bk, bn, lf, lc = f[7], f[8], f[9], f[10], f[11], f[12] == "1"
        num = lambda x: int(x) if x.isdigit() else None
        steps, bk, bn, secs = num(steps), num(bk), num(bn), num(secs) or 0
        label, key = next(((l, kk) for p, l, kk in _SD_MODELS if model.startswith(p)), (model.rsplit(".", 1)[0] or "picture", ""))
        loading_te = kind == "load" and not lc and lf and lf != model and "vae" not in lf.lower() and lf != "ae.safetensors"
        if enc:
            te = {"pct": 100, "note": "done"}
        elif loading_te and bn:
            te = {"pct": round(50 * bk / bn), "note": "loading %d %%" % round(100 * bk / bn)}
        else:
            te = {"pct": min(95, round(100 * secs / max(1, _sd_encode_expected(key)))), "note": "reading the prompt"}
        if vd:
            im = {"pct": 100, "note": "saving"}
        elif sd:
            im = {"pct": 100, "note": ("decoding %d/%d" % (bk, bn)) if kind == "step" and bn else "decoding"}
        elif ss and kind == "step" and bn:
            im = {"pct": round(100 * bk / bn), "note": "step %d of %d" % (bk, bn)}
        elif ss and kind == "load" and bn and not lc:
            im = {"pct": 0, "note": "loading the model %d %%" % round(100 * bk / bn)}
        elif ss:
            im = {"pct": 0, "note": "preparing the model" + (" · %d steps" % steps if steps else "")}
        else:
            im = {"pct": 0, "note": "waits for the text encoder"}
        out.append({"model": label, "key": key, "source": "benchmark" if "/bench" in log else "picture",
                    # the run's name: a benchmark's <model>__<mode> tag, or the picture's job id
                    "tag": os.path.basename(log)[:-4] if log.endswith(".log") else "",
                    "elapsed": secs, "te": te, "image": im})
    out.sort(key=lambda j: -j["elapsed"])
    return out


# --- what is downloading ------------------------------------------------------

_HF_FLAGS_WITH_VALUE = {"--local-dir", "--revision", "--repo-type", "--cache-dir", "--token", "--max-workers"}


def hf_args(cmdline):
    """repo, files, revision and repo type from an `hf download` command line (args split by \x1f)."""
    a = [x for x in (cmdline or "").split("\x1f") if x]
    try:
        a = a[a.index("download") + 1:]
    except ValueError:
        return None
    pos, opt, i = [], {}, 0
    while i < len(a):
        x = a[i]
        if x.startswith("--"):
            k, eq, v = x.partition("=")
            if eq:
                opt[k] = v
            elif k in _HF_FLAGS_WITH_VALUE and i + 1 < len(a):
                opt[k] = a[i + 1]; i += 1
            elif k in ("--include", "--exclude"):
                while i + 1 < len(a) and not a[i + 1].startswith("--"):
                    i += 1
        else:
            pos.append(x)
        i += 1
    if not pos:
        return None
    return {"repo": pos[0], "files": pos[1:], "rev": opt.get("--revision", "main"),
            "type": opt.get("--repo-type", "model")}


_hf_sizes = {}      # (type, repo, rev, file) -> (size or None, when asked)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def hf_size(kind, repo, rev, name):
    """A Hugging Face file's full size: the Hub's resolve URL answers a HEAD with it
    (X-Linked-Size on the redirect to the CDN, Content-Length for small files).
    Cached; a failed lookup is retried after 10 minutes."""
    key = (kind, repo, rev, name)
    hit = _hf_sizes.get(key)
    if hit and (hit[0] is not None or time.time() - hit[1] < 600):
        return hit[0]
    pre = {"dataset": "datasets/", "space": "spaces/"}.get(kind, "")
    url = "https://huggingface.co/%s%s/resolve/%s/%s" % (
        pre, urllib.parse.quote(repo), urllib.parse.quote(rev, safe=""), urllib.parse.quote(name))
    size = None
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "hermes-dashboard"})
        try:
            r = opener.open(req, timeout=4)
            h = r.headers
        except urllib.error.HTTPError as e:
            h = e.headers if 300 <= e.code < 400 else None
        if h is not None:
            v = h.get("X-Linked-Size") or h.get("Content-Length")
            size = int(v) if v and v.isdigit() and int(v) > 0 else None
    except (OSError, ValueError):
        size = None
    _hf_sizes[key] = (size, time.time())
    return size


def downloads(pc, prev, now, size_of=hf_size):
    """The downloads the probe found, newest numbers first. Returns (list, state for next time).

    Each: kind (hf|steam|pacman|other), name, detail, done and total bytes (total None = unknown),
    rate in bytes/s and eta in seconds (None until two probes agree). hf and pacman take their rate
    from the process's own network traffic, which is smooth; Steam from its counters.
    """
    prev = prev or {}
    rx_prev = prev.get("rx") or {}
    done_prev = prev.get("done") or {}
    dt_ok = lambda t0: t0 is not None and 0 < now - t0 <= 30
    rx = {}
    for k, v in pc.items():
        if k.startswith("rxproc_"):
            nm, _, b = v.partition("|")
            if b.isdigit():
                rx[k[7:]] = (nm, int(b))
    rx_rate = {}
    for pid, (nm, b) in rx.items():
        p = rx_prev.get(pid)
        if p and p[0] == nm and b >= p[1] and dt_ok(prev.get("t")):
            rx_rate[pid] = (b - p[1]) / (now - prev["t"])
    out, done_now, covered = [], {}, set()
    for k, v in pc.items():
        d = None
        if k.startswith("dl_hf_"):
            pid = k[6:]
            got, _, cmd = v.partition("|")
            args = hf_args(cmd)
            if not args or not got.isdigit():
                continue
            files = args["files"]
            total = size_of(args["type"], args["repo"], args["rev"], files[0]) if len(files) == 1 else None
            name = files[0].rsplit("/", 1)[-1] if len(files) == 1 else args["repo"]
            d = {"kind": "hf", "name": name, "detail": args["repo"], "done": int(got), "total": total,
                 "rate": rx_rate.get(pid)}
            covered.add(pid)
        elif k.startswith("dl_steam_"):
            parts = v.split("|", 2)
            if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
                continue
            d = {"kind": "steam", "name": parts[2] or "Steam app " + k[9:], "detail": "Steam",
                 "done": int(parts[0]), "total": int(parts[1]) or None, "rate": None}
            covered.update(p for p, (nm, _) in rx.items() if nm.startswith("steam"))
        elif k == "dl_pacman":
            got, _, n = v.partition("|")
            if not got.isdigit():
                continue
            d = {"kind": "pacman", "name": "System update", "detail": "%s package%s" % (n, "" if n == "1" else "s"),
                 "done": int(got), "total": None,
                 "rate": sum(r for p, r in rx_rate.items() if rx[p][0] == "pacman") or None}
            covered.update(p for p, (nm, _) in rx.items() if nm == "pacman")
        if d is None:
            continue
        done_now[k] = d["done"]
        if d["rate"] is None and k in done_prev and dt_ok(prev.get("t")) and d["done"] >= done_prev[k]:
            d["rate"] = (d["done"] - done_prev[k]) / (now - prev["t"])
        d["eta"] = ((d["total"] - d["done"]) / d["rate"]
                    if d["total"] and d["rate"] and d["rate"] > 1024 and d["done"] < d["total"] else None)
        out.append(d)
    # Busy receivers no downloader above accounts for (a browser, wget, a game launcher): name and speed.
    for pid, r in rx_rate.items():
        if pid not in covered and r >= 256 * 1024 and rx[pid][0] not in ("sshd-session", "sshd"):
            out.append({"kind": "other", "name": rx[pid][0], "detail": "", "done": None, "total": None,
                        "rate": r, "eta": None})
    out.sort(key=lambda d: -(d["rate"] or 0))
    return out[:4], {"t": now, "rx": rx, "done": done_now}


def gpu_temps(pc):
    """(junction, mem, edge, junction crit) in °C from the labelled hwmon sensors.

    Junction is the hottest point of the die and what throttles, so it is the
    headline temperature. Without labels (other drivers), the hottest sensor.
    """
    temps = {k[len("gpu_temp_"):]: _num(pc, k, 1000) for k in pc
             if k.startswith("gpu_temp_") and not k.endswith("_crit")}
    vals = [v for v in temps.values() if v is not None]
    junction = temps.get("junction")
    if junction is None:
        junction = max(vals) if vals else _num(pc, "gpu_temp", 1000)
    return junction, temps.get("mem"), temps.get("edge"), _num(pc, "gpu_temp_junction_crit", 1000)


_PCIE_GEN = {2.5: 1, 5.0: 2, 8.0: 3, 16.0: 4, 32.0: 5, 64.0: 6}


def pcie_info(pc):
    """The GPU's slot link as numbers plus one label, e.g. "Gen3 x16 · 8 GT/s"."""
    speed, width = _num(pc, "pcie_speed"), _num(pc, "pcie_width")
    mspeed, mwidth = _num(pc, "pcie_max_speed"), _num(pc, "pcie_max_width")
    gen = _PCIE_GEN.get(float(speed)) if speed else None
    gen_max = _PCIE_GEN.get(float(mspeed)) if mspeed else None
    link = None
    if speed and width:
        link = "%sx%d · %s GT/s" % (("Gen%d " % gen) if gen else "", width, ("%g" % speed))
    return {"pcie_gen": gen, "pcie_gen_max": gen_max, "pcie_width": width, "pcie_width_max": mwidth,
            "pcie_speed": speed, "pcie_link": link}


def _nvf(v):
    """One nvidia-smi CSV field as a float; "[N/A]", "[Not Supported]" and blanks are None."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def nvidia_gpus(pc):
    """The nvgpuN= lines (raw nvidia-smi CSV) as one dict per card, in index order."""
    out = []
    for k in sorted((k for k in pc if k.startswith("nvgpu")), key=lambda k: int(k[5:] or 0) if k[5:].isdigit() else 0):
        f = [x.strip() for x in str(pc[k]).split(",")]
        if len(f) < 13:
            continue
        mib = lambda x: _nvf(x) * 1048576 if _nvf(x) is not None else None
        out.append({"index": int(_nvf(f[0]) or 0), "util": _nvf(f[1]), "mem_used": mib(f[2]), "mem_total": mib(f[3]),
                    "temp": _nvf(f[4]), "temp_mem": _nvf(f[5]), "power": _nvf(f[6]), "power_cap": _nvf(f[7]),
                    "fan": _nvf(f[8]), "pcie_gen": _nvf(f[9]), "pcie_width": _nvf(f[10]),
                    "pcie_gen_max": _nvf(f[11]), "pcie_width_max": _nvf(f[12]), "name": ",".join(f[13:])})
    return out


_GEN_GTS = {1: 2.5, 2: 5.0, 3: 8.0, 4: 16.0, 5: 32.0, 6: 64.0}


def nvidia_stats(gpus):
    """The single-GPU figures the page's headline tiles take, from several cards:
    load = mean, memory and power = sum, temperature and fan = the hottest/fastest card,
    PCIe = the slowest link (the card in the narrower slot is what limits a split model)."""
    def vals(k):
        return [g[k] for g in gpus if g.get(k) is not None]
    def tot(k):
        v = vals(k)
        return sum(v) if v else None
    def top(k):
        v = vals(k)
        return max(v) if v else None
    util = vals("util")
    slow = min((g for g in gpus if g.get("pcie_gen") and g.get("pcie_width")),
               key=lambda g: _GEN_GTS.get(int(g["pcie_gen"]), 0) * g["pcie_width"], default=None)
    p = {"busy": sum(util) / len(util) if util else None,
         "vram_used": tot("mem_used"), "vram_total": tot("mem_total"),
         "temp": top("temp"), "temp_mem": top("temp_mem"), "temp_edge": None, "temp_crit": None,
         "power": tot("power"), "power_cap": tot("power_cap"),
         "fan": top("fan"), "fan_max": 100.0, "fan_unit": "%",
         "gpus": [{"index": g["index"], "name": g["name"], "util": g["util"], "mem_used": g["mem_used"],
                   "mem_total": g["mem_total"], "temp": g["temp"], "power": g["power"],
                   "power_cap": g["power_cap"], "fan": g["fan"]} for g in gpus]}
    link = {"pcie_gen": None, "pcie_gen_max": None, "pcie_width": None, "pcie_width_max": None,
            "pcie_speed": None, "pcie_link": None}
    if slow:
        gen, w = int(slow["pcie_gen"]), int(slow["pcie_width"])
        link = {"pcie_gen": gen, "pcie_gen_max": int(slow["pcie_gen_max"]) if slow.get("pcie_gen_max") else None,
                "pcie_width": w, "pcie_width_max": int(slow["pcie_width_max"]) if slow.get("pcie_width_max") else None,
                "pcie_speed": _GEN_GTS.get(gen),
                "pcie_link": "Gen%d x%d · %g GT/s" % (gen, w, _GEN_GTS.get(gen, 0))}
    p.update(link)
    return p


def pc_stats(pc, cpu_watts, cpu_pct, net=(None, None)):
    """snap["pc"]: every figure is a number, or None when the probe had nothing."""
    mt, ma = _num(pc, "mem_total"), _num(pc, "mem_avail")
    mem_used = (mt - ma) * 1024 if mt is not None and ma is not None else None
    junction, mem_t, edge, crit = gpu_temps(pc)
    gpu_w = _num(pc, "gpu_power", 1e6)
    total = ((cpu_watts + gpu_w + SYSTEM_OVERHEAD_W) / PSU_EFFICIENCY
             if cpu_watts is not None and gpu_w is not None else None)
    p = {
        "os": pc.get("_os"),
        "busy": _num(pc, "gpu_busy"),
        "vram_used": _num(pc, "vram_used"), "vram_total": _num(pc, "vram_total") or None,
        "temp": junction, "temp_mem": mem_t, "temp_edge": edge, "temp_crit": crit,
        "power": gpu_w, "power_cap": _num(pc, "gpu_power_cap", 1e6) or None,
        "fan": _num(pc, "gpu_fan"), "fan_max": _num(pc, "gpu_fan_max") or None,
        "mem_used": mem_used, "mem_total": mt * 1024 if mt is not None else None,
        "ram_pct": 100.0 * mem_used / (mt * 1024) if mem_used is not None and mt else None,
        "load": _num(pc, "load"),
        "uptime": _num(pc, "uptime"),
        "cpu_model": pc.get("cpu_model") or None,
        "ncpu": _num(pc, "ncpu"),
        "cpu_watts": cpu_watts,
        "cpu_pct": cpu_pct,
        "cpu_temp": _num(pc, "cpu_temp", 1000) or None,
        "cpu_freq": _num(pc, "cpu_freq", 1e6) or None,
        "cpu_freq_max": _num(pc, "cpu_freq_max", 1e6) or None,
        "total_watts": total,
        "net_rx": net[0], "net_tx": net[1],
    }
    p.update(pcie_info(pc))
    nv = nvidia_gpus(pc)
    if nv:
        p.update(nvidia_stats(nv))
        gpu_w = p["power"]
        p["total_watts"] = ((cpu_watts + gpu_w + SYSTEM_OVERHEAD_W) / PSU_EFFICIENCY
                            if cpu_watts is not None and gpu_w is not None else None)
    return p


# Strata's start, for the Monitor's progress bar (pc-setup/llm-engine reports it).
# Phases in order; the experts (~30 GB into RAM) are nearly all of the wait, so
# that stretch of the bar follows the memory the unit has filled so far against
# what the last full start of this model took (or Strata's own "about N GB").
_LOAD_PHASES = {"start": 2, "weights": 5, "experts": 8, "cache": 93, "almost": 98}
_load_track = {}   # memory high-water mark and when it last grew, to tell slow from stuck


def strata_load(pc, now=None):
    """Progress of a running Strata start, or None when the probe sent none."""
    phase = pc.get("strata_load_phase")
    if phase not in _LOAD_PHASES:
        return None
    now = time.time() if now is None else now
    mem, full = _num(pc, "strata_load_mem"), _num(pc, "strata_load_mem_full")
    about = _num(pc, "strata_load_about_gb")
    target = full or (about * 1e9 if about else None)
    pct = _LOAD_PHASES[phase]
    if phase == "experts" and mem and target:
        pct = 8 + 84 * min(1.0, mem / target)
    # A new start (elapsed went backwards: systemd restarted it) begins a new track.
    secs = _num(pc, "strata_load_s")
    t = _load_track
    if not t or (secs is not None and t.get("secs") is not None and secs + 5 < t["secs"]):
        t.clear()
        t.update(mem=0, phase=None, moved=now)
    if (mem and mem > t["mem"] + 256 * 2**20) or phase != t["phase"]:
        t["moved"] = now
    t.update(mem=max(t["mem"], mem or 0), phase=phase, secs=secs)
    restarts = int(_num(pc, "strata_restarts") or 0)
    return {"phase": phase, "pct": round(min(pct, 99), 1), "secs": secs,
            "mem": mem, "target": target, "restarts": restarts,
            "err": pc.get("strata_load_err") or None,
            "still_s": round(now - t["moved"])}


def poll_once(st, t0):
    """One poller cycle: probe everything and return the new snapshot.

    st carries what must survive between cycles (the CPU counter samples).
    The PC probe is the slow one, so the agent check runs beside it.
    """
    f_agent = _pool.submit(probe_agent)
    pc = probe_pc()
    tok = probe_tokens()
    agent = f_agent.result()

    prev_cpu, gap = st.get("cpu"), 3 * st.get("interval", POLL_SECONDS)
    cpu_watts, cpu_pct, st["cpu"] = cpu_deltas(prev_cpu, pc, t0, gap)
    net = net_rates(prev_cpu, st["cpu"], gap) if pc else (None, None)

    gen_rate = gen_age = gts = None

    # Which engine has the GPU. "loading" while Strata reads its weights.
    # While Strata generates, its own live rate is the figure shown.
    engine = None
    if pc and pc.get("engine_avail") == "1":
        if pc.get("engine_strata") in ("active", "activating"):
            engine = {"active": "strata",
                      "state": pc.get("strata_state") or "loading",
                      "model": pc.get("strata_model") or "strata"}
            if engine["state"] in ("loading", "activating"):
                engine["load"] = strata_load(pc, t0)
            else:
                _load_track.clear()
            tps = _num(pc, "strata_tok_s")
            if engine["state"] == "generating" and tps and tps > 0:
                gen_rate, gen_age = tps, 0.0
        elif pc.get("engine_h3") in ("active", "activating"):
            # the H3 video server borrowed the GPU; it hands it back by itself after the videos
            engine = {"active": "h3", "state": "rendering" if pc.get("h3_state") == "rendering" else "ready"}
        else:
            engine = {"active": None, "state": "none"}

    # on / off / mixed for the monitors, or None when it cannot be known
    # (PC unreachable, booted into Windows, or no display attached at all).
    monitors = None
    if pc:
        m_on, m_off = _num(pc, "mon_on") or 0, _num(pc, "mon_off") or 0
        monitors = "mixed" if m_on and m_off else "on" if m_on else "off" if m_off else None

    snap = {"ok": True, "stale": False, "ts": t0,
            "online": pc is not None,
            "monitors": monitors,
            "dark": dark_state({"monitors": monitors, "rgb": ((pc.get("rgb") or None) if pc and pc.get("rgb_avail") == "1" else None)}),
            "engine": engine,
            "strata_models": strata_models(pc),
            "strata_default": (pc or {}).get("strata_model") or "strata",
            # Strata's own page, linked from the header while it runs.
            # The key is deliberately not passed to the browser.
            "strata_url": STRATA_URL or None,
            # Studio tab only when the H3 video engine is configured (removed from the PC 02.12.2026).
            "video": bool(H3_URL),
            # Lighting preset, or None when it cannot be known: PC down,
            # booted into Windows, or OpenRGB not set up on it.
            "rgb": ((pc.get("rgb") or None)
                    if pc and pc.get("rgb_avail") == "1" else None),
            "rgb_auto": ((pc.get("rgb_auto") == "active")
                         if pc and pc.get("rgb_avail") == "1" else None),
            # ssh reachable, so GPU/CPU/RAM figures are available.
            "host_stats": pc is not None,
            "gen_rate": gen_rate, "gen_age": gen_age,
            "gen_ts": gts if gen_rate is not None and gts else None,
            "last_request": None,
            "home": on_home_lan(), "relay": RELAY_HOST,
            # The poller's current cadence: POLL_SECONDS, or IDLE_POLL_SECONDS
            # while nobody watches.
            "poll_s": st.get("interval", POLL_SECONDS),
            # Age of the token numbers. None when this host owns state.db
            # directly (the Mac), a number of seconds when it is a synced
            # copy, so the page can say so instead of implying live data.
            "tokens_age": (None if not STATE_SYNC_FROM else
                           (None if not STATE_SYNCED["at"]
                            else t0 - STATE_SYNCED["at"])),
            "tokens_sync_error": STATE_SYNCED["error"] if STATE_SYNC_FROM else None,
            "agent": agent,
            # Progress of a Manage → "Boot into" request (see boot_action).
            "boot": boot_status()}

    if pc:
        snap["pc"] = pc_stats(pc, cpu_watts, cpu_pct, net)
        try:
            snap["pc"]["pictures"] = sd_jobs(pc)
        except Exception:
            traceback.print_exc()
            snap["pc"]["pictures"] = []
        try:
            snap["pc"]["downloads"], st["dl"] = downloads(pc, st.get("dl"), t0)
        except Exception:                      # never let this cost the rest of the snapshot
            traceback.print_exc()
            snap["pc"]["downloads"] = []
    if tok:
        c, ti, to, cr, cw, rz, ns = tok["tot"]
        snap["tokens"] = {
            "calls": c, "in": ti, "out": to, "cache_read": cr,
            "cache_write": cw, "reasoning": rz, "sessions": ns,
            "models": [{"name": m[0], "calls": m[1], "in": m[2],
                        "out": m[3], "cached": m[4]} for m in tok["models"]],
        }
        if tok["cur"]:
            sid, model, cc, ci, co, cch, fs, ls = tok["cur"]
            snap["tokens"]["current"] = {
                "id": sid, "model": model, "calls": cc, "in": ci, "out": co,
                "cached": cch, "span": max(1.0, (ls or 0) - (fs or 0)),
                "idle": time.time() - (ls or 0),
            }

    # One sample per series; all None while the PC cannot be reached.
    sample = {}
    p = snap.get("pc")
    if p:
        sample = {"gpu_util": p["busy"], "gpu_mem_used": p["vram_used"], "gpu_temp": p["temp"],
                  "gpu_power": p["power"], "cpu": p["cpu_pct"],
                  "tok_s": live_tok_s(snap) or 0,
                  "total_watts": p["total_watts"], "cpu_temp": p["cpu_temp"], "ram_pct": p["ram_pct"],
                  "gpu_fan": p["fan"], "gpu_mem_temp": p["temp_mem"],
                  "net_rx": p.get("net_rx"), "net_tx": p.get("net_tx")}
        for g in (p.get("gpus") or [])[:_MAX_GPUS]:
            for k in _GPU_SERIES:
                sample["gpu%d_%s" % (g["index"], k)] = g.get(k)
    with _hist_lock:
        for k in _HIST_KEYS:
            _hist[k].append(sample.get(k))
            del _hist[k][:-120]
    return snap


def live_tok_s(s):
    """The decode rate to show as "now", or None when nothing is generating.

    Strata's own live rate while it generates.
    """
    e = s.get("engine") or {}
    if e.get("active") == "strata":
        return s.get("gen_rate") if e.get("state") == "generating" else None
    return None


_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe")


def poller():
    """Background loop. Owns all the slow I/O so HTTP stays instant.

    A failing cycle must not kill the thread (the page would freeze on the last
    snapshot forever): the traceback goes to stderr, the last good data stays,
    and the snapshot is flagged ok=False / stale=True with the error until the
    next good cycle. "ts" keeps the time of that last good data.
    """
    st = {"cpu": None, "interval": POLL_SECONDS}
    while True:
        t0 = time.time()
        try:
            snap = poll_once(st, t0)
            with _lock:
                _snapshot.clear()
                _snapshot.update(snap)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            with _lock:
                _snapshot.update(ok=False, stale=True, error=("poller: %s" % e)[:200],
                                 error_ts=time.time())
        st["interval"] = IDLE_POLL_SECONDS if viewer_idle() else POLL_SECONDS
        _view_event.wait(max(0.2, st["interval"] - (time.time() - t0)))
        _view_event.clear()


# --- the page ----------------------------------------------------------------
# The page is Strata's own web UI (MIT, copied into ui/ from the Strata repo) plus
# a Manage tab (ui/web/manage.js). This server answers the relative paths that
# page calls — health, metrics, v1/chat/completions, ... — by forwarding them to
# Strata while it holds the GPU, and by filling them from this dashboard's own
# probe otherwise. So the one page keeps working when Strata is off,
# and when the PC sleeps (Manage → Wake), which Strata's page on the PC cannot.
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
UI_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2",
            ".txt": "text/plain; charset=utf-8"}


def ui_file(rel):
    """(bytes, content type) for a file under ui/, or None. Text gets the page identity."""
    path = os.path.normpath(os.path.join(UI_DIR, rel))
    if not path.startswith(UI_DIR + os.sep) or not os.path.isfile(path):
        return None
    ext = os.path.splitext(path)[1]
    with open(path, "rb") as f:
        body = f.read()
    if ext in (".html", ".js", ".webmanifest"):
        body = body.replace(b"__PC_NAME__", PC_NAME.encode())
    return body, UI_TYPES.get(ext, "application/octet-stream")


# The tab icon: the dashboard's activity trace.
FAVICON_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" '
               b'fill="#0d1117"/><path d="M3 20h5.5l3-9.5 4 16 3-8H29" fill="none" stroke="#34d399" '
               b'stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/></svg>')

# Strata's page talks to these (relative) paths.
STRATA_PATHS = ("health", "api/health", "metrics", "status", "config", "settings", "mcp",
                "models", "props", "slots", "load", "unload")
# Paths that run the model, run tools, change settings or drive the PC (power,
# engine, monitors, lights): tailnet devices only. The dashboard is also
# reachable from the home Wi-Fi with no login, and the Hermes agent behind the
# chat has a terminal on the Mac. api/wake stays open on purpose: the Mac's copy
# and the zimaos relay call it, and waking a sleeping PC is harmless.
CONTROL_PATHS = ("v1/", "config", "settings", "load", "unload", "mcp", "slots", "props",
                 "api/chats", "api/builder", "api/video",
                 "api/power", "api/engine", "api/display", "api/rgb", "api/rgbauto")

# Host names a request may arrive under, besides IP literals, localhost, bare
# MagicDNS names (no dot) and *.ts.net. Anything else is DNS rebinding: a page
# on some domain that was re-pointed at this box. Also the extra Origins (by
# host) allowed to send writes. Comma list, e.g. "dash.example.org".
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("HERMES_ALLOWED_HOSTS", "").split(",") if h.strip()}
# A chat with a picture or a video's start frame is base64 inside JSON: a few MB.
MAX_BODY = 64 * 1024 * 1024

# h3-engine ("Video" tab): MiniMax H3 text/image-to-video on the PC. It borrows the GPU from
# Strata per video and gives it back by itself. Key added here, never sent to the browser.
H3_URL = os.environ.get("HERMES_H3_URL", "").rstrip("/")
H3_KEY = os.environ.get("HERMES_H3_KEY", "")

# strata-agent ("Builder" in the chat): Finn's own coding agent on the PC. The page talks to it through
# /api/builder/* and this server adds the key, so the key never reaches a browser.
BUILDER_URL = os.environ.get("HERMES_BUILDER_URL", "").rstrip("/")
BUILDER_KEY = os.environ.get("HERMES_BUILDER_KEY", "")

# The Hermes agent's OpenAI-compatible API server (gateway platform api_server).
AGENT_URL = os.environ.get("HERMES_AGENT_URL", "").rstrip("/")
AGENT_KEY = os.environ.get("HERMES_AGENT_KEY", "")
# Hermes provider name for the PC's engine (see ~/.hermes/config.yaml).
AGENT_PROVIDER_STRATA = os.environ.get("HERMES_AGENT_PROVIDER_STRATA", "custom:strata")
# Added to plain-model chats that may use Strata's web tools (see _chat).
RESEARCH_NOTE = ("You can search the web with the search and fetch_content tools. Search, then read only the 2-4 most "
                 "relevant pages. Shops and big sites often block page reads (403/404): then use what the search "
                 "results already say instead of trying more pages. Stop using tools after about 6 calls and always "
                 "finish with a written answer that names your sources (with links).")

# Put in front of every plain-model chat: without it Strata's Qwen model introduced itself as
# Claude and denied it could see pictures. Kept short and fixed per day so Strata's prompt
# cache still hits on every turn.
IDENTITY_NOTE = ("You are {model}, an open-weights language model running locally on Finn's own PC "
                 "({pc}) and reached through his private web dashboard. You are not Claude, ChatGPT or any "
                 "cloud assistant, and nothing leaves this PC. Today is {date}. {pictures} You have no memory "
                 "between chats and cannot run code or touch files; for that Finn uses the dashboard's Agent "
                 "chat. Answer in the language Finn writes in (usually German or English).")
STRATA_LABEL = "Qwen3.8-Flash-Next (a 125B mixture-of-experts model) served by the Strata engine"


def system_note(model, pictures, research):
    note = IDENTITY_NOTE.format(
        model=model, pc=PC_NAME, date=time.strftime("%A, %d %B %Y"),
        pictures="You can see pictures Finn attaches." if pictures else "You cannot see pictures in this setup.")
    return note + ("\n\n" + RESEARCH_NOTE if research else "")


# A phrase only the dashboard's own note contains. Matching on it (not on "You
# are ...") keeps a system prompt the user wrote, which may well start that way.
IDENTITY_MARK = "reached through his private web dashboard"
assert IDENTITY_MARK in IDENTITY_NOTE


def with_system(body, note):
    """The dashboard's note first; drop a copy of an earlier note so a resent chat doesn't stack them."""
    msgs = [m for m in body.get("messages") or [] if not (
        isinstance(m, dict) and m.get("role") == "system" and (
            m.get("content") == RESEARCH_NOTE or IDENTITY_MARK in str(m.get("content", ""))))]
    body["messages"] = [{"role": "system", "content": note}] + msgs


# Strata-only request fields other servers would reject or ignore.
STRATA_ONLY_FIELDS = ("strata_mcp", "experimental_speed_projection")


# --- chat history -------------------------------------------------------------
# Every conversation is one JSON file, so the Mac and the phone see the same list
# (Strata's page alone keeps one chat in each browser's localStorage). On zimaos
# /data is the persistent ./state volume. Read and written from tailnet clients only.
CHATS_DIR = os.environ.get("HERMES_CHATS_DIR") or (
    "/data/chats" if os.path.isdir("/data") else os.path.expanduser("~/.hermes-dashboard/chats"))
_chats_lock = threading.Lock()


def _chat_path(cid):
    if not cid or len(cid) > 48 or not all(c.isalnum() or c == "-" for c in cid):
        return None
    return os.path.join(CHATS_DIR, cid + ".json")


def chats_list():
    out = []
    with _chats_lock:
        if not os.path.isdir(CHATS_DIR):
            return out
        for name in os.listdir(CHATS_DIR):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(CHATS_DIR, name)) as f:
                    c = json.load(f)
            except (OSError, ValueError):
                continue
            out.append({"id": c.get("id"), "title": c.get("title") or "New chat", "updated": c.get("updated", 0),
                        "target": c.get("target"), "count": len(c.get("messages") or []),
                        "project": (c.get("builder") or {}).get("project")})
    return sorted(out, key=lambda c: c["updated"], reverse=True)


def chat_get(cid):
    p = _chat_path(cid)
    if not p or not os.path.isfile(p):
        return None
    with _chats_lock, open(p) as f:
        return json.load(f)


def chat_put(cid, data):
    """Create or update. A title is kept once set (renamed or derived from the first question)."""
    p = _chat_path(cid)
    if not p or not isinstance(data, dict):
        return None
    with _chats_lock:
        os.makedirs(CHATS_DIR, exist_ok=True)
        cur = {}
        if os.path.isfile(p):
            try:
                with open(p) as f:
                    cur = json.load(f)
            except (OSError, ValueError):
                cur = {}
        cur["id"] = cid
        cur.setdefault("created", time.time())
        for k in ("messages", "target", "model", "builder"):
            if k in data:
                cur[k] = data[k]
        if data.get("title"):
            cur["title"] = str(data["title"])[:120]
        if not cur.get("title"):
            first = next((m.get("text") for m in cur.get("messages") or []
                          if m.get("role") == "user" and m.get("text")), "")
            if first:
                first = " ".join(first.split())
                cur["title"] = first[:60] + ("…" if len(first) > 60 else "")
        cur["updated"] = time.time()
        tmp = p + ".part"
        with open(tmp, "w") as f:
            json.dump(cur, f)
        os.replace(tmp, p)       # never a half-written chat
        return {k: cur.get(k) for k in ("id", "title", "updated", "target")}


def chat_delete(cid):
    p = _chat_path(cid)
    with _chats_lock:
        if p and os.path.isfile(p):
            os.remove(p)
            return True
    return False


# strata-voice server (https, because browsers only give a page the microphone over https), e.g.
# https://<pc>.<tailnet>.ts.net/ - the dashboard must then also be opened over https (tailscale serve).
VOICE_URL = os.environ.get("HERMES_VOICE_URL", "").rstrip("/")
# This dashboard's own https address (tailscale serve). Set = tailnet visitors on http are sent there.
HTTPS_URL = os.environ.get("HERMES_HTTPS_URL", "").rstrip("/")


def _tailnet(ip):
    """Tailscale's CGNAT range (100.64.0.0/10) or this host itself."""
    if ip in ("127.0.0.1", "::1"):
        return True
    try:
        a, b = (int(x) for x in ip.split(".")[:2])
        return a == 100 and 64 <= b <= 127
    except ValueError:
        return False


def _snap():
    with _lock:
        return dict(_snapshot)


def _split_host(netloc):
    """("name", "port") from "name:port", "[v6]:port" or a bare name; lower-cased."""
    h = (netloc or "").strip().lower()
    if h.startswith("["):
        name, _, rest = h[1:].partition("]")
        return name, rest.lstrip(":")
    if h.count(":") == 1:
        name, _, port = h.partition(":")
        return name, port
    return h, ""


def _host_ok(host):
    """Is this Host header one this dashboard can legitimately be reached by?"""
    name, port = _split_host(host)
    if not name:
        return False
    if name in ALLOWED_HOSTS or ("%s:%s" % (name, port)) in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name == "localhost" or "." not in name or name.endswith(".ts.net")


def _same_netloc(a, b):
    """host:port equality, ignoring scheme and the scheme's default port."""
    na, pa = _split_host(a)
    nb, pb = _split_host(b)
    pa = "" if pa in ("80", "443") else pa
    pb = "" if pb in ("80", "443") else pb
    return bool(na) and (na, pa) == (nb, pb)


def _request_allowed(method, path, headers, client_ip):
    """None when the request may proceed, else (status, message). Runs before any body is read.

    - Control paths (and every PUT/DELETE) only from the tailnet or this host.
    - Writes and control paths must name a Host this box is known by: stops
      DNS rebinding, where a hostile domain is re-pointed at the dashboard.
    - A browser's Origin, when sent, must be the dashboard itself: stops
      another site's page posting to it (CSRF). Server-to-server callers (the
      wake relay, the h3 skill, curl) send no Origin and are unaffected.
      Behind `tailscale serve` (client = loopback) X-Forwarded-Host counts too.
    - A body must be JSON and at most MAX_BODY: a cross-site form can only send
      text/plain or form types without a CORS preflight, and nothing here
      takes those.
    """
    h = {str(k).lower(): v for k, v in (headers.items() if hasattr(headers, "items") else [])}
    control = path.startswith(CONTROL_PATHS)
    write = method in ("POST", "PUT", "DELETE")
    if (control or method in ("PUT", "DELETE")) and not _tailnet(client_ip):
        if method == "POST":
            return 403, ("Chat, model settings and PC controls only from a Tailscale device — "
                         "the agent behind them can run commands on the Mac.")
        return 403, "Only from a Tailscale device."
    if write or control:
        host = h.get("host") or ""
        if host and not _host_ok(host):
            return 403, "Unknown Host header. Add it to HERMES_ALLOWED_HOSTS if this name is yours."
        origin = h.get("origin")
        if origin is not None:
            o = urllib.parse.urlsplit(origin.strip().lower())
            fwd = h.get("x-forwarded-host") if client_ip in ("127.0.0.1", "::1") else None
            ok = bool(o.scheme and o.netloc) and (
                _same_netloc(o.netloc, host) or (fwd and _same_netloc(o.netloc, fwd.split(",")[0]))
                or (o.hostname or "") in ALLOWED_HOSTS or o.netloc in ALLOWED_HOSTS)
            if not ok:
                return 403, "Cross-site request refused."
    if method in ("POST", "PUT"):
        raw_len = (h.get("content-length") or "0").strip()
        try:
            n = int(raw_len)
        except ValueError:
            return 400, "bad Content-Length"
        if n < 0:
            return 400, "bad Content-Length"
        if n > MAX_BODY:
            return 413, "request body too large"
        if n:
            ctype = (h.get("content-type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return 415, "send JSON (Content-Type: application/json)"
    return None


def strata_up(s=None):
    s = s or _snap()
    e = s.get("engine") or {}
    return bool(STRATA_URL) and e.get("active") == "strata" and e.get("state") != "loading"


def installed_models(s, max_age=0.0):
    """The models of the engine holding the GPU (Strata only since Ollama was removed)."""
    engine = (s.get("engine") or {}).get("active")
    if not s.get("online"):
        raise ValueError("%s is asleep — wake it under Manage." % PC_NAME)
    if engine == "strata":
        model = (s.get("engine") or {}).get("model") or (s.get("strata") or {}).get("model") or "strata"
        return {"engine": engine, "default": model,
                "data": s.get("strata_models") or [{"id": model, "object": "model", "label": model if model != "strata" else "Strata 125B"}],
                "strata_models": s.get("strata_models") or [], "state": (s.get("engine") or {}).get("state")}
    if engine == "h3":
        raise ValueError("The GPU is making a video (H3). Chat is back a few minutes after the last video, "
                         "or choose an engine under Manage.")
    raise ValueError("No model engine is running. Start Strata under Manage.")


def synth_health(s):
    e = s.get("engine") or {}
    if not s.get("online"):
        model = "%s (asleep)" % PC_NAME
    elif e.get("active") == "strata":
        model = "Strata (loading)"
    else:
        model = "no engine running"
    return {"status": "ok", "model": model, "images": False, "api_key": False, "loaded": bool(s.get("online")),
            "max_context": 0, "service": "dashboard"}


def hardware(p, tok_s=None):
    """Strata's /metrics "hardware" block from snap["pc"]; None wherever the probe had nothing.

    The gpu_pcie_* names are the ones the PCIe card reads. amdgpu exposes no
    PCIe throughput counter, so gpu_pcie_rx_mb (and disk) stay None.
    """
    if not p:
        return {}
    return {"gpu_util": p.get("busy"), "gpu_mem_used": p.get("vram_used"), "gpu_mem_total": p.get("vram_total"),
            "gpu_temp": p.get("temp"), "gpu_mem_temp": p.get("temp_mem"), "gpu_edge_temp": p.get("temp_edge"),
            "gpu_temp_crit": p.get("temp_crit"),
            "gpu_power": p.get("power"), "gpu_power_limit": p.get("power_cap"),
            "gpu_fan": p.get("fan"), "gpu_fan_max": p.get("fan_max"), "gpu_fan_unit": p.get("fan_unit") or "rpm",
            "gpus": p.get("gpus") or [],
            "gpu_pcie_gen": p.get("pcie_gen"), "gpu_pcie_gen_max": p.get("pcie_gen_max"),
            "gpu_pcie_width": p.get("pcie_width"), "gpu_pcie_width_max": p.get("pcie_width_max"),
            "gpu_pcie_link": p.get("pcie_link"), "gpu_pcie_rx_mb": None, "gpu_pcie_tx_mb": None,
            "disk_read_mb": None, "disk_write_mb": None,
            "cpu": p.get("cpu_pct"), "cpu_temp": p.get("cpu_temp"),
            "cpu_freq": p.get("cpu_freq"), "cpu_freq_max": p.get("cpu_freq_max"),
            "cpu_watts": p.get("cpu_watts"), "total_watts": p.get("total_watts"),
            "ram_used": p.get("mem_used"), "ram_total": p.get("mem_total"), "ram_pct": p.get("ram_pct"),
            "tok_s": tok_s}


def live_state(s, tok_s):
    """The Monitor's state word when the dashboard (not Strata) answers /metrics."""
    e = s.get("engine") or {}
    if not s.get("online"):
        return "asleep"
    if e.get("active") == "h3" and e.get("state") == "rendering":
        return "rendering"
    if e.get("state") in ("loading", "activating"):
        return "loading"
    return "generating" if tok_s else "idle"


def gpu_label(p):
    """The GPU's name for the page: NVIDIA cards name themselves ("2× RTX 3060"); anything else (amdgpu
    has no name in sysfs) is HERMES_GPU_LABEL. So swapping cards needs no .env edit."""
    names = [str(g.get("name") or "").replace("NVIDIA ", "").replace("GeForce ", "").strip()
             for g in (p or {}).get("gpus") or []]
    names = [n for n in names if n]
    if not names:
        return GPU_LABEL
    if len(set(names)) == 1:
        return names[0] if len(names) == 1 else "%d× %s" % (len(names), names[0])
    return " + ".join(names)


def synth_metrics(s):
    """Strata's /metrics shape, filled from this dashboard's probe — while Strata is off, loading or asleep."""
    p = s.get("pc") or {}
    gen = live_tok_s(s)
    live = {"state": live_state(s, gen), "engine": (s.get("engine") or {}).get("active"),
            "queued": 0, "tok_s": gen, "phase": None,
            "prompt_tokens": None, "generated": None, "max_tokens": None, "prefill_tok_s_mean": None}
    with _hist_lock:
        hist = {k: list(v) for k, v in _hist.items()}
    reqs = []
    return {"engine": {"model": synth_health(s)["model"], "max_context": 0},
            "live": live, "requests": reqs, "requests_kept": len(reqs), "totals": {}, "conversation_cache": None,
            "hardware": hardware(p, gen), "history": hist, "time": time.time(), "ts": s.get("ts"),
            "stale": bool(s.get("stale")),
            "hardware_static": {"gpu_name": gpu_label(p), "cpu_name": p.get("cpu_model"),
                                "threads": p.get("ncpu"), "cores": (p.get("ncpu") or 0) // 2 or None,
                                "psutil": True}}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, code, msg):
        self._send(code, {"error": {"message": msg, "type": "dashboard"}})

    def _gate(self, method, path):
        """_request_allowed for this request; sends the refusal and returns False when refused."""
        bad = _request_allowed(method, path, self.headers, self.client_address[0])
        if bad:
            # The body (if any) is never read; close so it is not parsed as the next request.
            self.close_connection = True
            self._err(*bad)
            return False
        return True

    def _body(self):
        """The request body. Only called after _gate, which vetted Content-Length."""
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _json_field(self, raw, key, default=""):
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            return default
        return d.get(key, default) if isinstance(d, dict) else default

    def _hermes_events(self, r):
        """Relay the Hermes agent's SSE, turning its tool events into the page's tool blocks.

        Hermes announces each tool as `event: hermes.tool.progress` + `data: {tool, emoji,
        label, toolCallId, status}`. Strata's page already draws tool calls from a chunk's
        `strata_mcp` field (call -> running, result -> done), so each Hermes event is
        re-emitted in that shape; everything else passes through untouched.
        """
        started, buf, event = {}, b"", None
        while True:
            chunk = r.read1(65536)
            if not chunk:
                break
            buf += chunk
            out = []
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode("utf-8", "replace")
                if text.startswith("event:"):
                    event = text[6:].strip()
                    continue                          # re-emitted below as a plain data line
                if event == "hermes.tool.progress" and text.startswith("data:"):
                    event = None
                    try:
                        x = json.loads(text[5:])
                    except ValueError:
                        continue
                    cid = x.get("toolCallId") or x.get("tool") or "tool"
                    name = x.get("tool") or "tool"
                    if x.get("status") == "running":
                        started[cid] = (time.time(), x.get("label") or "")
                        mcp = {"event": "call", "id": cid, "name": name, "server": "Hermes",
                               "tool": ((x.get("emoji") or "") + " " + name).strip(),
                               "arguments": {"what": x.get("label") or ""}}
                    else:
                        ok = x.get("status") in ("completed", "done", "ok", "success")
                        t0, label = started.pop(cid, (time.time(), ""))
                        # the block's one-line preview: what the tool worked on (Hermes sends no result)
                        mcp = {"event": "result", "id": cid, "ok": ok, "ms": int((time.time() - t0) * 1000),
                               "text": label if ok else (x.get("error") or x.get("status") or "failed")}
                    out.append(b"data: " + json.dumps({"strata_mcp": mcp}).encode() + b"\n")
                    continue
                if event and text.startswith("data:"):
                    event = None                      # other hermes.* events: not drawn
                    continue
                out.append(line + b"\n")
            if out:
                self.wfile.write(b"".join(out))
                self.wfile.flush()
        if buf:
            self.wfile.write(buf)
            self.wfile.flush()

    def _proxy(self, url, method, body=None, key="", stream=False, timeout=30, hermes=False):
        """Forward to url; stream=True relays an SSE answer chunk by chunk."""
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("Authorization", "Bearer " + key)
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            self._send(e.code, e.read() or b"{}", e.headers.get("Content-Type") or "application/json")
            return
        except Exception as e:
            self._err(502, "upstream not reachable: %s" % str(e)[:120])
            return
        with r:
            if not stream:
                self._send(r.status, r.read(), r.headers.get("Content-Type") or "application/json")
                return
            self.send_response(r.status)
            self.send_header("Content-Type", r.headers.get("Content-Type") or "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                if hermes:
                    return self._hermes_events(r)
                while True:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass      # the page pressed Stop: dropping the upstream ends the run there too

    def _strata_metrics(self, url, s):
        """Strata's /metrics with the GPU temperature swapped for the probe's junction sensor,
        so the page shows junction, not edge, whichever engine runs. The probe's own extras
        (memory temp, fan, CPU temp, system draw, PCIe link) fill keys Strata leaves empty;
        Strata reads its sensors through NVML, which an AMD card does not have."""
        req = urllib.request.Request(url)
        if STRATA_KEY:
            req.add_header("Authorization", "Bearer " + STRATA_KEY)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read() or b"{}", e.headers.get("Content-Type") or "application/json")
        except Exception as e:
            return self._err(502, "upstream not reachable: %s" % str(e)[:120])
        if not isinstance(d, dict):
            return self._send(200, d)
        p = s.get("pc") or {}
        hot = p.get("temp")
        hw = d.get("hardware") if isinstance(d.get("hardware"), dict) else None
        if hw is not None and p:
            for k, v in hardware(p).items():
                if hw.get(k) is None and k != "tok_s":
                    hw[k] = v
            hw["gpu_mem_temp"] = p.get("temp_mem")
            if hot is not None:
                hw["gpu_temp"] = hot
                gpus = hw.get("gpus") or []
                if len(gpus) == 1 and isinstance(gpus[0], dict):
                    gpus[0]["temp"] = hot
        hist = d.get("history")
        if hot is not None and isinstance(hist, dict) and isinstance(hist.get("gpu_temp"), list):
            # Only swap whole series of the same length: the page draws every
            # series against one time axis, and ours runs on its own clock.
            n = len(hist["gpu_temp"])
            with _hist_lock:
                mine, mem = list(_hist["gpu_temp"]), list(_hist["gpu_mem_temp"])
            if len(mine) == n and any(v is not None for v in mine):
                hist["gpu_temp"] = mine
                hist["gpu_mem_temp"] = mem
        if isinstance(hist, dict) and isinstance(hist.get("gpu_util"), list) and len(p.get("gpus") or []) > 1:
            # Several cards: the page draws one line per card from gpuN_* series Strata does not keep.
            # Ours are right-aligned to Strata's length (newest sample last on both), padded with gaps.
            n = len(hist["gpu_util"])
            with _hist_lock:
                for k in _hist:
                    if k.startswith("gpu") and k[3:4].isdigit() and k not in hist:
                        v = _hist[k][-n:] if n else []
                        hist[k] = [None] * (n - len(v)) + v
        return self._send(200, d)

    def _builder(self, method, path, query, raw):
        """/api/builder/<x> -> strata-agent's /api/<x> (health -> /health). Event streams are relayed live."""
        if not BUILDER_URL:
            return self._err(503, "Builder is not configured on this dashboard (HERMES_BUILDER_URL).")
        rest = path[len("api/builder/"):]
        if ".." in rest or not all(c.isalnum() or c in "-_/" for c in rest):
            return self._err(400, "bad path")
        if rest == "health":
            if not _snap().get("online"):
                return self._err(503, "%s is asleep — wake it under Manage." % PC_NAME)
            return self._proxy(BUILDER_URL + "/health", "GET", None, "", timeout=5)
        stream = method == "GET" and rest.endswith("/events")
        url = BUILDER_URL + "/api/" + rest + (("?" + query) if query else "")
        return self._proxy(url, method, raw if method == "POST" else None, BUILDER_KEY, stream,
                           timeout=3600 if stream else 30)

    def _video(self, method, path, query, raw):
        """/api/video/<x> -> h3-engine. health -> /health, files/<id>/<name> -> /files/... (Range passed on)."""
        if not H3_URL:
            return self._err(503, "Video is not configured on this dashboard (HERMES_H3_URL).")
        rest = path[len("api/video/"):]
        if ".." in rest or not all(c.isalnum() or c in "-_/." for c in rest):
            return self._err(400, "bad path")
        if not _snap().get("online"):
            return self._err(503, "%s is asleep — wake it under Manage." % PC_NAME)
        if rest == "health":
            return self._proxy(H3_URL + "/health", "GET", None, "", timeout=5)
        if rest.startswith("files/") and method == "GET":
            return self._video_file(H3_URL + "/" + rest)
        url = H3_URL + "/api/" + rest + (("?" + query) if query else "")
        return self._proxy(url, method, raw if method == "POST" else None, H3_KEY, timeout=60)

    def _video_file(self, url):
        """Stream a clip or poster with Range support (Safari will not play a video without it)."""
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + H3_KEY})
        if self.headers.get("Range"):
            req.add_header("Range", self.headers["Range"])
        try:
            r = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read() or b"{}", e.headers.get("Content-Type") or "application/json")
        except Exception as e:
            return self._err(502, "video server not reachable: %s" % str(e)[:120])
        with r:
            self.send_response(r.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control"):
                if r.headers.get(h):
                    self.send_header(h, r.headers[h])
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    chunk = r.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _chat(self, raw):
        """POST v1/chat/completions from the page: the model on the PC, or the Hermes agent."""
        s = _snap()
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._err(400, "bad JSON")
        if not isinstance(body, dict):
            return self._err(400, "Chat request must be a JSON object.")
        up = strata_up(s)
        if not up:
            for k in STRATA_ONLY_FIELDS:
                body.pop(k, None)
        stream = bool(body.get("stream"))
        e = s.get("engine") or {}
        selected = self.headers.get("X-Chat-Model")
        if not selected and isinstance(body.get("model"), str) and body["model"] in STRATA_MODELS:
            selected = body["model"]
        selected_engine = self.headers.get("X-Chat-Engine")
        if selected and s.get("online") and selected_engine and selected_engine != e.get("active"):
            return self._err(409, "The engine changed. Refresh the model picker and send again.")
        if selected and e.get("active") == "strata" and selected not in ("strata", e.get("model") or "strata"):
            return self._err(409, "A different Strata model is active. Refresh the model picker and send again.")
        if (self.headers.get("X-Chat-Target") or "model") == "agent":
            if not AGENT_URL:
                return self._err(503, "The Hermes agent is not configured on this dashboard (HERMES_AGENT_URL).")
            # reasoning_effort too: the page sends its own (Strata's default "high"); the agent's
            # provider sets "low" in Hermes, which keeps each tool round quick.
            for k in STRATA_ONLY_FIELDS + ("seed", "top_k", "reasoning_effort"):
                body.pop(k, None)
            # The agent thinks with whatever holds the PC's GPU; asleep, with its own default.
            body.pop("provider", None)
            body["model"] = "hermes-agent"
            if s.get("online") and e.get("active") == "strata" and e.get("state") != "loading":
                body.update(provider=AGENT_PROVIDER_STRATA, model="strata")
            return self._proxy(AGENT_URL + "/v1/chat/completions", "POST", json.dumps(body).encode(),
                               AGENT_KEY, stream, timeout=900, hermes=True)
        if not s.get("online"):
            return self._err(503, "%s is asleep — wake it under Manage." % PC_NAME)
        if e.get("active") == "h3":
            return self._err(503, "The GPU is making a video (H3). Chat is back a few minutes after the last "
                                  "video, or choose an engine under Manage.")
        if up:
            body["model"] = e.get("model") or body.get("model") or "strata"
            if isinstance(body.get("messages"), list):
                # With web tools the model kept reading shop pages that answer 403 until it hit
                # mcp.max_rounds, and Strata ends an answer there without any text. The research
                # part keeps it to a few reads and makes it always finish with an answer.
                with_system(body, system_note(STRATA_LABEL, True, bool(body.get("strata_mcp"))))
            return self._proxy(STRATA_URL + "/v1/chat/completions", "POST", json.dumps(body).encode(),
                               STRATA_KEY, stream, timeout=900)
        if e.get("active") == "strata":
            return self._err(503, "Strata is still loading — about 80 s after the switch.")
        return self._err(503, "No model engine is running. Start Strata under Manage.")

    def _strata_path(self, method, path, query, raw):
        s = _snap()
        if strata_up(s):
            url = STRATA_URL + "/" + path + (("?" + query) if query else "")
            if path == "metrics" and method == "GET":
                return self._strata_metrics(url, s)
            return self._proxy(url, method, raw if method == "POST" else None, STRATA_KEY)
        if path in ("health", "api/health"):
            return self._send(200, synth_health(s))
        if path == "metrics":
            if not s.get("online"):
                return self._err(503, "%s is asleep" % PC_NAME)
            return self._send(200, synth_metrics(s))
        if path == "mcp":           # no MCP servers while Strata is off: an empty list, not an error
            return self._send(200, {"servers": [], "tools": 0})
        if path == "models":
            try:
                return self._send(200, dict(installed_models(s), object="list"))
            except Exception:
                return self._err(503, "Could not read installed models. Check the engine under Manage.")
        # config / settings / mcp / load / unload are Strata's own: absent while it is off,
        # which the page already handles (it hides those cards).
        return self._err(404, "only while Strata runs")

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path = u.path.lstrip("/")
        if not self._gate("GET", path):
            return
        if path in ("api/stats", "metrics", "api/models"):
            mark_view()           # somebody is watching: keep (or get) the poller at full speed
        if path == "api/stats":
            with _lock:
                snap = dict(_snapshot)
            snap["boot"] = boot_status()    # live: a just-pressed switch must not show the last job's "done"
            return self._send(200, json.dumps(snap).encode())
        if path == "api/models":
            try:
                return self._send(200, installed_models(_snap()))
            except ValueError as e:
                return self._err(503, str(e))
            except Exception:
                return self._err(503, "Could not read installed models. Check the engine under Manage.")
        if path in ("", "index.html"):
            # a tailnet device on plain http gets the https address (only there may the page use the microphone);
            # only the page redirects, API calls stay as they are. LAN devices without Tailscale stay on http.
            ip = self.client_address[0]
            if HTTPS_URL and ip not in ("127.0.0.1", "::1") and _tailnet(ip):
                self.send_response(302)
                self.send_header("Location", HTTPS_URL + "/" + (("?" + u.query) if u.query else ""))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            f = ui_file("index.html")
            return self._send(200, f[0], f[1]) if f else self._err(500, "ui/index.html missing")
        if path == "favicon.ico":
            return self._send(200, FAVICON_SVG, "image/svg+xml")
        if path.startswith("fonts/"):      # tokens.css asks for /fonts/..., the files sit in web/fonts
            path = "web/" + path
        if path.startswith("web/"):
            f = ui_file(path)
            return self._send(200, f[0], f[1]) if f else self._err(404, "not found")
        if path == "api/voice":            # strata-voice (talk to the model); empty url = no voice button
            return self._send(200, json.dumps({"url": VOICE_URL}).encode())
        if path.startswith("api/builder/"):
            return self._builder("GET", path, u.query, None)
        if path.startswith("api/video/"):
            return self._video("GET", path, u.query, None)
        if path == "api/bench":
            return self._send(200, bench_list())
        if path == "api/pic":
            mark_view()
            return self._send(200, pic_state())
        if path.startswith(("api/bench/img/", "api/pic/img/", "api/compare/img/", "api/steps/img/")):
            q = urllib.parse.parse_qs(u.query)
            if path.startswith("api/steps/img/"):            # api/steps/img/<model>/<file>.png
                mdl, _, fn = urllib.parse.unquote(path[len("api/steps/img/"):]).partition("/")
                if not BENCH_DIR or not _STEP_MODEL.match(mdl):
                    return self._err(404, "no such picture")
                path = "api/steps/img/" + fn
                step_folder = os.path.join(BENCH_DIR, "steps", mdl)
            folder = (step_folder if path.startswith("api/steps/img/")
                      else PIC_DIR if path.startswith("api/pic/img/")
                      else (os.path.join(BENCH_DIR, "compare") if BENCH_DIR else "") if path.startswith("api/compare/img/")
                      else None)
            got = bench_image(urllib.parse.unquote(path.split("/img/", 1)[1]), (q.get("v") or [""])[0],
                              (q.get("size") or [""])[0] == "thumb", folder)
            if not got:
                return self._err(404, "no such picture (or the PC is asleep)")
            body, ctype = got
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "private, max-age=86400")   # the URL carries the mtime
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        if path == "api/chats":
            return self._send(200, chats_list())
        if path.startswith("api/chats/"):
            c = chat_get(path[len("api/chats/"):])
            return self._send(200, c) if c else self._err(404, "no such chat")
        if path in STRATA_PATHS or path.startswith("v1/"):
            if path == "v1/models":
                path = "models"
            return self._strata_path("GET", path, u.query, None)
        if path in ("manifest.webmanifest", "icon-192.png", "icon-512.png", "apple-touch-icon.png"):
            f = ui_file(path)
            ctype = "application/manifest+json" if path.endswith("manifest") else "image/png"
            return self._send(200, f[0], ctype) if f else self._err(404, "not found")
        self._err(404, "not found")

    def do_HEAD(self):
        """GET without the body (_send and the proxies check self.command)."""
        self.do_GET()

    def do_PUT(self):
        path = urllib.parse.urlsplit(self.path).path.lstrip("/")
        if not self._gate("PUT", path):
            return
        raw = self._body()
        if path.startswith("api/chats/"):
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                return self._err(400, "bad JSON")
            r = chat_put(path[len("api/chats/"):], data)
            return self._send(200, r) if r else self._err(400, "bad chat id")
        self._err(404, "not found")

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path.lstrip("/")
        if not self._gate("DELETE", path):
            return
        if path.startswith("api/chats/"):
            return self._send(200, {"ok": chat_delete(path[len("api/chats/"):])})
        if path.startswith("api/video/jobs/"):
            return self._video("DELETE", path, "", None)
        self._err(404, "not found")

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        path = u.path.lstrip("/")
        if not self._gate("POST", path):
            return
        raw = self._body()
        if path == "v1/chat/completions":
            return self._chat(raw)
        if path.startswith("api/builder/"):
            return self._builder("POST", path, u.query, raw)
        if path.startswith("api/video/"):
            return self._video("POST", path, u.query, raw)
        if path in ("api/pic", "api/pic/cancel"):
            mark_view()
            try:
                req = json.loads(raw or b"{}")
            except ValueError:
                req = {}
            if not isinstance(req, dict):
                req = {}
            return self._send(200, pic_start(req) if path == "api/pic" else pic_cancel(req.get("id")))
        if path in STRATA_PATHS or path.startswith("v1/"):
            return self._strata_path("POST", path, u.query, raw)
        if path.startswith("api/"):
            mark_view()           # a button was pressed: show its effect at full poll speed
        if path == "api/power":
            ok, msg = power_action(self._json_field(raw, "action"))
        elif path == "api/boot":
            ok, msg = boot_action(self._json_field(raw, "os"))
        elif path == "api/display":
            ok, msg = display_action(self._json_field(raw, "action"))
        elif path == "api/dark":
            ok, msg = dark_action(bool(self._json_field(raw, "on", False)))
        elif path == "api/rgbauto":
            ok, msg = rgb_auto_action(bool(self._json_field(raw, "on", False)))
        elif path == "api/rgb":
            ok, msg = rgb_action(self._json_field(raw, "color"))
        elif path == "api/engine":
            ok, msg = engine_action(self._json_field(raw, "engine"), self._json_field(raw, "model"))
        elif path == "api/wake":
            # direct=1 comes from another dashboard relaying to us: broadcast
            # locally only, never relay onward, so the two can't ping-pong.
            if "direct=1" in (u.query or ""):
                sent = wake_direct()
                ok = bool(sent)
                msg = ("magic packet broadcast on the local network" if ok
                       else "relay is not on the PC's LAN")
            else:
                ok, msg = wake()
        else:
            return self._err(404, "not found")
        self._send(200, {"ok": ok, "message": msg})

    def log_message(self, *a):
        pass  # keep the terminal clean


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-p", "--port", type=int, default=8765)
    ap.add_argument("-b", "--bind", default="0.0.0.0",
                    help="0.0.0.0 exposes it to the tailnet (default); "
                         "127.0.0.1 keeps it local-only")
    args = ap.parse_args()

    # Pull state.db first so the token panel has data on the very first paint,
    # then keep both loops running in the background.
    threading.Thread(target=state_syncer, daemon=True).start()
    threading.Thread(target=poller, daemon=True).start()
    # 0.0.0.0 by default: the page is meant to be opened from the LAN and the
    # tailnet. Everything that changes something is fenced by _request_allowed
    # (tailnet-only control paths, Host/Origin checks); -b 127.0.0.1 keeps it local.
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    print("hermes-dashboard  →  http://localhost:%d" % args.port)
    if args.bind != "127.0.0.1":
        ts = ""
        try:
            ts = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                text=True, timeout=4).stdout.strip().splitlines()[0]
        except Exception:
            try:
                ts = subprocess.run(
                    ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
                    capture_output=True, text=True, timeout=4).stdout.strip().splitlines()[0]
            except Exception:
                ts = ""
        if ts:
            print("from any tailnet device  →  http://%s:%d" % (ts, args.port))
    print("ctrl-c to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
