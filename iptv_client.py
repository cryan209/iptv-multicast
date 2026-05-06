#!/usr/bin/env python3
"""
iptv_client.py — IPTV multicast thin-client

Listens for a server discovery beacon on the multicast group, fetches the
channel list and per-device config, then launches mpv in fullscreen kiosk
mode with a channel-switching OSD overlay.

Usage:
  python3 iptv_client.py [--beacon-addr ADDR] [--mac MAC] [--no-discover]
                         [--m3u URL] [--config-url URL]

Key bindings (when mpv is running):
  c / OK    Toggle channel list overlay
  UP/DOWN   Navigate channel list
  0-9       Type channel number, auto-switches after 1 s
  ENTER     Switch to highlighted channel
  ESC       Close overlay
  Alt+F2    TTY2 (shell escape hatch via kernel, not mpv)
"""

import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Constants — must match iptv_multicast.py
# ---------------------------------------------------------------------------

BEACON_ADDR      = "239.255.43.21"
BEACON_PORT      = 4321
BEACON_TIMEOUT   = 60    # seconds to wait per listen attempt
RELOAD_PORT      = 4322  # unicast UDP poke from server → client
POLL_INTERVAL    = 60    # seconds between config + channel refreshes

# ---------------------------------------------------------------------------
# Embedded mpv Lua script (written to tmpdir at runtime)
# ---------------------------------------------------------------------------

_LUA_SCRIPT = r"""
local utils  = require 'mp.utils'
local msg    = require 'mp.msg'

local channels       = {}
local selected       = 1
local overlay_vis    = false
local num_buf        = ""
local num_timer      = nil
local channels_file  = mp.get_opt("iptv-channels-file") or "/tmp/iptv_channels.json"

local function load_channels()
    local f = io.open(channels_file, "r")
    if not f then return end
    local raw = f:read("*all")
    f:close()
    local parsed = utils.parse_json(raw)
    if parsed and #parsed > 0 then
        channels = parsed
    end
end

local function osd_list()
    if not overlay_vis or #channels == 0 then
        mp.osd_message("", 0)
        return
    end
    local half  = 5
    local si    = math.max(1, selected - half)
    local ei    = math.min(#channels, si + half * 2)
    local lines = {}
    for i = si, ei do
        local ch = channels[i]
        if i == selected then
            table.insert(lines, string.format("▶ %3d  %s", ch.number, ch.name))
        else
            table.insert(lines, string.format("  %3d  %s", ch.number, ch.name))
        end
    end
    mp.osd_message(table.concat(lines, "\n"), 3600)
end

local function show_now_playing()
    if channels[selected] then
        mp.osd_message(
            string.format("▶  %d.  %s", channels[selected].number, channels[selected].name),
            4)
    end
end

local function do_switch()
    if not channels[selected] then return end
    overlay_vis = false
    mp.osd_message("", 0)
    mp.commandv("loadfile", channels[selected].url, "replace")
    mp.add_timeout(0.8, show_now_playing)
end

-- Toggle overlay
mp.add_key_binding("c",     "iptv-toggle", function()
    load_channels()
    overlay_vis = not overlay_vis
    if overlay_vis then osd_list() else mp.osd_message("", 0) end
end)
mp.add_key_binding("ENTER", "iptv-enter", function()
    if overlay_vis then do_switch() else
        overlay_vis = true
        load_channels()
        osd_list()
    end
end)
mp.add_key_binding("ESC",   "iptv-close", function()
    overlay_vis = false
    mp.osd_message("", 0)
end)
mp.add_key_binding("UP",    "iptv-up",   function()
    if not overlay_vis then return end
    selected = math.max(1, selected - 1)
    osd_list()
end)
mp.add_key_binding("DOWN",  "iptv-down", function()
    if not overlay_vis then return end
    selected = math.min(#channels, selected + 1)
    osd_list()
end)
mp.add_key_binding("PGUP",  "iptv-pgup", function()
    if not overlay_vis then return end
    selected = math.max(1, selected - 10)
    osd_list()
end)
mp.add_key_binding("PGDWN", "iptv-pgdn", function()
    if not overlay_vis then return end
    selected = math.min(#channels, selected + 10)
    osd_list()
end)

-- Number keys: buffer digits, jump after 1 s idle
local function flush_number()
    local n = tonumber(num_buf)
    num_buf = ""
    if not n then return end
    if n >= 1 and n <= #channels then
        selected = n
        if overlay_vis then
            osd_list()
        else
            do_switch()
        end
    end
end

for i = 0, 9 do
    mp.add_key_binding(tostring(i), "iptv-num-" .. i, function()
        num_buf = num_buf .. tostring(i)
        mp.osd_message("Channel: " .. num_buf, 3600)
        if num_timer then num_timer:kill() end
        num_timer = mp.add_timeout(1.0, flush_number)
    end)
end

-- Server-push reload
mp.register_script_message("iptv-reload", function()
    load_channels()
    if overlay_vis then osd_list() end
    msg.info("channel list reloaded")
end)

load_channels()
show_now_playing()
"""

# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------

def get_mac() -> str:
    """Return the MAC of the first non-loopback interface."""
    for p in sorted(Path("/sys/class/net").iterdir()):
        if p.name == "lo":
            continue
        addr_file = p / "address"
        if addr_file.exists():
            mac = addr_file.read_text().strip()
            if mac and mac != "00:00:00:00:00:00":
                return mac
    # Fallback: try getifaddrs via socket
    return "00:00:00:00:00:00"


def _join_multicast(sock: socket.socket, group: str):
    mreq = struct.pack("4sL", socket.inet_aton(group), socket.INADDR_ANY)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def listen_for_beacon(timeout: int = BEACON_TIMEOUT) -> Optional[dict]:
    """Block until a valid beacon arrives or timeout expires."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", BEACON_PORT))
    except OSError as e:
        print(f"  warn: cannot bind beacon port {BEACON_PORT}: {e}", file=sys.stderr)
        return None
    _join_multicast(sock, BEACON_ADDR)
    sock.settimeout(timeout)
    print(f"Waiting for server beacon on {BEACON_ADDR}:{BEACON_PORT} (timeout {timeout}s)…")
    try:
        while True:
            try:
                data, _ = sock.recvfrom(4096)
                beacon = json.loads(data.decode())
                if beacon.get("type") == "iptv-multicast":
                    print(f"  Found server: {beacon.get('server_name')} @ {beacon.get('base_url')}")
                    return beacon
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
    except socket.timeout:
        return None
    finally:
        sock.close()


def fetch_url(url: str, timeout: int = 15) -> Optional[bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        print(f"  warn: {url}: {e}", file=sys.stderr)
        return None


def parse_m3u(content: str) -> list[dict]:
    """Parse a client M3U into [{number, name, url, group}, ...]."""
    channels = []
    idx = 0
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXTINF:"):
            name_m = re.search(r',(.+)$', line)
            group_m = re.search(r'group-title="([^"]*)"', line)
            name  = name_m.group(1).strip() if name_m else f"Channel {idx+1}"
            group = group_m.group(1) if group_m else ""
            if i + 1 < len(lines):
                url = lines[i + 1].strip()
                if url and not url.startswith("#"):
                    idx += 1
                    channels.append({"number": idx, "name": name, "url": url, "group": group})
                    i += 2
                    continue
        i += 1
    return channels


# ---------------------------------------------------------------------------
# mpv control
# ---------------------------------------------------------------------------

def _has_display() -> bool:
    """True if an X11/Wayland display is available."""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _drm_connector() -> str:
    """Return the first connected DRM connector name, or 'auto'."""
    drm_base = Path("/sys/class/drm")
    if not drm_base.exists():
        return "auto"
    for entry in sorted(drm_base.iterdir()):
        status_file = entry / "status"
        if status_file.exists():
            try:
                if status_file.read_text().strip() == "connected":
                    # entry.name is e.g. "card0-HDMI-A-1" → strip "card0-"
                    parts = entry.name.split("-", 1)
                    if len(parts) == 2:
                        print(f"  DRM connector: {parts[1]}")
                        return parts[1]
            except OSError:
                pass
    return "auto"


def _has_alsa() -> bool:
    """True if at least one ALSA PCM playback device node exists."""
    import glob
    return bool(glob.glob("/dev/snd/pcm*p*"))


def launch_mpv(url: str, ipc_socket: str, lua_path: str,
               channels_path: str, volume: int = 80) -> subprocess.Popen:
    drm_mode = not _has_display()

    cmd = [
        "mpv",
        "--fullscreen",
        "--no-config",
        f"--input-ipc-server={ipc_socket}",
        f"--script={lua_path}",
        f"--script-opts=iptv-channels-file={channels_path}",
        f"--volume={volume}",
        "--cache=yes",
        "--cache-secs=6",
        "--demuxer-max-bytes=64MiB",
        "--really-quiet",
        "--idle=yes",
        "--hwdec=vaapi",
        "--hwdec-codecs=all",
    ]

    env = os.environ.copy()

    if drm_mode:
        connector = _drm_connector()
        cmd += ["--vo=drm", f"--drm-connector={connector}"]
        # In DRM mode, keep terminal access so mpv can handle VT keyboard events.
        # --no-terminal would suppress the VT ioctl layer that delivers key input.
        env["LIBVA_DRIVER_NAME"] = "radeonsi"
        env["LIBVA_DRI_DEVICE"] = "/dev/dri/renderD128"
    else:
        cmd += ["--no-terminal"]

    if _has_alsa():
        # hw:0,0 bypasses dmix (software mixer) which fails on headless systems
        cmd += ["--ao=alsa", "--alsa-device=hw:0,0"]
    else:
        print("  No ALSA device found, using null audio output")
        cmd += ["--ao=null"]

    cmd.append(url)
    return subprocess.Popen(cmd, env=env)


def mpv_ipc(ipc_socket: str, *cmd_args):
    """Send a single IPC command to mpv; silently ignore errors."""
    payload = json.dumps({"command": list(cmd_args)}) + "\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(ipc_socket)
            s.sendall(payload.encode())
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Reload poke listener (server can UDP-poke us on RELOAD_PORT)
# ---------------------------------------------------------------------------

def _start_poke_listener(reload_event: threading.Event):
    def _listen():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", RELOAD_PORT))
        except OSError:
            return
        sock.settimeout(1)
        while True:
            try:
                data, _ = sock.recvfrom(256)
                pkt = json.loads(data.decode())
                if pkt.get("type") == "iptv-reload":
                    reload_event.set()
            except (socket.timeout, Exception):
                pass
    t = threading.Thread(target=_listen, daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def _wait_for_boot(timeout: int = 120):
    """Block until kernel modules and network are available.

    iptv_client.py is started from inittab on TTY1 before OpenRC finishes,
    so we spin here until iptv-modloop has mounted /lib/modules and at least
    one non-loopback interface has an IPv4 address.
    """
    import glob
    kver = os.uname().release
    deadline = time.monotonic() + timeout
    dots = 0
    while time.monotonic() < deadline:
        modules_ok = os.path.isdir(f"/lib/modules/{kver}")
        # Any interface with an assigned address (skip lo)
        net_ok = any(
            p.name != "lo" and (p / "operstate").exists()
            and (p / "operstate").read_text().strip() == "up"
            for p in Path("/sys/class/net").iterdir()
        )
        if modules_ok and net_ok:
            print()
            return
        if dots % 5 == 0:
            status = []
            if not modules_ok:
                status.append("modloop")
            if not net_ok:
                status.append("net")
            print(f"\rWaiting for: {', '.join(status)}{'.' * (dots % 4 + 1)}   ", end="", flush=True)
        dots += 1
        time.sleep(1)
    print("\nBoot wait timed out — continuing anyway")


def main():
    import argparse
    ap = argparse.ArgumentParser(description="IPTV multicast thin-client")
    ap.add_argument("--beacon-addr", default=BEACON_ADDR)
    ap.add_argument("--mac",  default="", help="Override detected MAC address")
    ap.add_argument("--no-discover", action="store_true",
                    help="Skip beacon discovery (requires --m3u)")
    ap.add_argument("--m3u",        default="", help="Direct M3U URL (bypass discovery)")
    ap.add_argument("--config-url", default="", help="Direct client config URL (bypass discovery)")
    ap.add_argument("--volume", type=int, default=-1, help="Override volume 0-100")
    args = ap.parse_args()

    _wait_for_boot()

    mac = args.mac or get_mac()
    print(f"Client MAC: {mac}")

    tmpdir = tempfile.mkdtemp(prefix="iptv-client-")
    channels_path = f"{tmpdir}/channels.json"
    lua_path      = f"{tmpdir}/iptv_client.lua"
    ipc_socket    = f"{tmpdir}/mpv.sock"

    Path(lua_path).write_text(_LUA_SCRIPT)

    reload_event = threading.Event()
    _start_poke_listener(reload_event)

    mpv_proc: Optional[subprocess.Popen] = None

    def _cleanup(sig=None, _frame=None):
        if mpv_proc and mpv_proc.poll() is None:
            mpv_proc.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _cleanup)
    signal.signal(signal.SIGINT,  _cleanup)

    beacon      = None
    m3u_url     = args.m3u
    config_url  = args.config_url

    # Fallback server URL written into the apkovl at build time.
    # Used when multicast beacon can't get through (e.g. IGMP snooping).
    _fallback_base = ""
    _server_file = Path("/etc/iptv-server")
    if _server_file.exists():
        _fallback_base = _server_file.read_text().strip()

    while True:
        # ── Discover server ──────────────────────────────────────────────
        if not args.no_discover and not m3u_url:
            _beacon_misses = 0
            while beacon is None:
                beacon = listen_for_beacon()
                if beacon is None:
                    _beacon_misses += 1
                    if _fallback_base and _beacon_misses >= 2:
                        print(f"Beacon timeout x{_beacon_misses}, falling back to {_fallback_base}")
                        m3u_url    = f"{_fallback_base}/client.m3u"
                        config_url = f"{_fallback_base}/clients/{mac}.json"
                        break
                    print("No beacon, retrying in 15 s…")
                    time.sleep(15)
            if beacon is not None:
                m3u_url = beacon.get("m3u_url", "")
                if not config_url:
                    tmpl = beacon.get("config_url", "")
                    config_url = tmpl.replace("{mac}", mac)

        if not m3u_url:
            sys.exit("No M3U URL available. Pass --m3u or run the server beacon.")

        # ── Fetch per-client config ──────────────────────────────────────
        client_cfg: dict = {}
        if config_url:
            raw = fetch_url(config_url)
            if raw:
                try:
                    client_cfg = json.loads(raw)
                    # Record our IP back to the server (server reads this on next push)
                    # (informational — server parses it when using client-config get)
                except json.JSONDecodeError:
                    pass

        volume       = args.volume if args.volume >= 0 else client_cfg.get("volume", 80)
        start_ch     = client_cfg.get("start_channel", "")

        # ── Fetch + parse channel list ───────────────────────────────────
        raw_m3u = fetch_url(m3u_url)
        if not raw_m3u:
            print("Could not fetch M3U, retrying in 30 s…")
            time.sleep(30)
            continue

        channels = parse_m3u(raw_m3u.decode("utf-8", errors="replace"))
        if not channels:
            print("M3U parsed but contained no channels, retrying in 30 s…")
            time.sleep(30)
            continue

        print(f"Loaded {len(channels)} channels")
        Path(channels_path).write_text(json.dumps(channels))

        # Pick starting URL
        start_url = channels[0]["url"]
        if start_ch:
            for ch in channels:
                if ch["name"] == start_ch:
                    start_url = ch["url"]
                    break

        # ── Launch / restart mpv ─────────────────────────────────────────
        if mpv_proc is None or mpv_proc.poll() is not None:
            if os.path.exists(ipc_socket):
                os.unlink(ipc_socket)
            mpv_proc = launch_mpv(start_url, ipc_socket, lua_path, channels_path, volume)
            print(f"mpv launched (pid {mpv_proc.pid})")

        # ── Poll loop ────────────────────────────────────────────────────
        last_poll = time.monotonic()
        while mpv_proc.poll() is None:
            now = time.monotonic()

            # Server poke received or poll interval elapsed
            if reload_event.is_set() or (now - last_poll >= POLL_INTERVAL):
                reload_event.clear()
                last_poll = now

                # Refresh per-client config
                if config_url:
                    raw = fetch_url(config_url)
                    if raw:
                        try:
                            new_cfg = json.loads(raw)
                            if new_cfg != client_cfg:
                                client_cfg = new_cfg
                                new_vol = new_cfg.get("volume", volume)
                                if new_vol != volume:
                                    mpv_ipc(ipc_socket, "set_property", "volume", new_vol)
                                    volume = new_vol
                        except json.JSONDecodeError:
                            pass

                # Refresh channel list
                raw_m3u = fetch_url(m3u_url)
                if raw_m3u:
                    new_ch = parse_m3u(raw_m3u.decode("utf-8", errors="replace"))
                    if new_ch and new_ch != channels:
                        channels = new_ch
                        Path(channels_path).write_text(json.dumps(channels))
                        mpv_ipc(ipc_socket, "script-message", "iptv-reload")
                        print(f"Channel list updated ({len(channels)} channels)")

            time.sleep(2)

        print(f"mpv exited (code {mpv_proc.returncode}), restarting in 3 s…")
        time.sleep(3)


if __name__ == "__main__":
    main()
