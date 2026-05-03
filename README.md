# IPTV → UDP Multicast on Linux

Stream IPTV channels as UDP multicast on your LAN. Each channel runs as an
independent `ffmpeg` process managed by systemd. Clients subscribe using any
IPTV player that supports UDP multicast (VLC, Kodi, TiviMate, etc.).

---

## Files

| File | Purpose |
|------|---------|
| `install.sh` | Install dependencies, tune kernel, create service user |
| `iptv_multicast.py` | Parse M3U, select channels, generate services |
| `multicast_output/systemd/` | Generated `.service` files (after `generate`) |
| `multicast_output/client.m3u` | Client playlist pointing to multicast addresses |
| `multicast_output/deploy.sh` | Copies services to systemd and starts them |

---

## Quick Start

### 1. Install prerequisites

```bash
sudo bash install.sh
```

This installs `ffmpeg`, tunes UDP buffer sizes, creates a system user `iptv`,
adds a persistent multicast route for `239.0.0.0/8`, and installs the script
to `/opt/iptv-multicast/`.

### 2. Copy your M3U playlist

```bash
cp your_playlist.m3u /opt/iptv-multicast/playlist.m3u
```

### 3. Select channels to multicast

```bash
python3 /opt/iptv-multicast/iptv_multicast.py select \
  -m /opt/iptv-multicast/playlist.m3u \
  -c /opt/iptv-multicast/config.json
```

You'll be shown your channel list (grouped by M3U group-title) and prompted
to enter a selection:

- `1,3,5` — specific channels by number
- `1-20` — a range
- `News` — all channels whose name or group contains "News"
- `all` — every channel (careful with bandwidth!)
- Mixed: `1-5,Sport,42`

Then enter a base multicast address (default `239.1.1.1`) and port (default
`1234`). Channels are assigned sequential addresses:
`239.1.1.1:1234`, `239.1.1.2:1234`, `239.1.1.3:1234` …

The config is saved to `config.json`.

### 4. Generate systemd services and client M3U

```bash
python3 /opt/iptv-multicast/iptv_multicast.py generate \
  -c /opt/iptv-multicast/config.json \
  -o /opt/iptv-multicast/output
```

This creates:
- One `.service` file per channel in `output/systemd/`
- `output/client.m3u` — point your IPTV player at this file
- `output/deploy.sh` — deploys everything

### 5. Deploy

```bash
sudo bash /opt/iptv-multicast/output/deploy.sh
```

This copies the service files to `/etc/systemd/system/`, enables them to
start on boot, and starts them immediately.

### 6. Check status

```bash
# Quick status for all iptv services
systemctl status 'iptv-*'

# Or via the script
python3 /opt/iptv-multicast/iptv_multicast.py status \
  -c /opt/iptv-multicast/config.json

# Follow logs for a specific channel
journalctl -fu iptv-bbc-one.service
```

---

## Client Setup

Point your IPTV player at `output/client.m3u` (copy it somewhere accessible
on your LAN, or serve it via a simple HTTP server).

**VLC** — open `client.m3u` normally. To open a single channel:
```
vlc udp://@239.1.1.1:1234
```

**Kodi / TiviMate / IPTV Smarters** — add `client.m3u` as an M3U source.
For best results, place the file on a web server reachable from your clients:

```bash
# Serve on port 8080 from the output directory
python3 -m http.server 8080 --directory /opt/iptv-multicast/output
```

Then use `http://<server-ip>:8080/client.m3u` as the playlist URL.

---

## Managing Channels

**Add/remove channels** — re-run `select` and `generate`, then `deploy.sh`
again. Services for removed channels will need to be stopped manually:

```bash
sudo systemctl stop iptv-old-channel.service
sudo systemctl disable iptv-old-channel.service
sudo rm /etc/systemd/system/iptv-old-channel.service
sudo systemctl daemon-reload
```

**Stop all streams temporarily:**
```bash
sudo systemctl stop 'iptv-*'
```

**Start all streams:**
```bash
sudo systemctl start 'iptv-*'
```

---

## Network Notes

- Multicast addresses `239.0.0.0/8` are *administratively scoped* — safe for
  private LANs and won't leak to the internet.
- Each channel uses its own multicast group address (`239.x.x.x`), all on the
  same port (`1234` by default).
- **Managed switches** — ensure IGMP Snooping is enabled so multicast traffic
  is only forwarded to ports that have subscribed clients. Without it, all
  multicast traffic is flooded to every port.
- **Unmanaged switches** — multicast is flooded to all ports, which is fine
  for small setups but wastes bandwidth at scale.
- **VLANs** — if your clients are on a different VLAN/subnet you'll need
  multicast routing (PIM) or a multicast proxy (e.g. `smcrouted`).
- The `ttl=5` in the ffmpeg output limits streams to 5 network hops —
  sufficient for any LAN, prevents accidental internet leakage.

---

## Troubleshooting

### Stream not playing on client

```bash
# Check the service is running
systemctl is-active iptv-channel-name.service

# Watch ffmpeg output
journalctl -fu iptv-channel-name.service

# Verify multicast packets are leaving the server
sudo tcpdump -i eth0 'udp and dst net 239.0.0.0/8' -c 20
```

### ffmpeg exits immediately

Usually a bad source URL. Test the source directly:
```bash
ffmpeg -i "http://your-source-url/stream" -t 5 -f null -
```

### No multicast route

```bash
ip route show | grep 239
# If missing:
sudo ip route add 239.0.0.0/8 dev eth0
```

### High CPU usage

Source streams are copied without transcoding (`-c copy`). If CPU is high,
the source may be using a codec that requires software demuxing. Check:
```bash
ffprobe -i "http://source-url/stream" 2>&1 | grep Stream
```
MPEG-TS/H.264 or H.265 streams should copy at near-zero CPU.

---

## Architecture

```
IPTV Provider (unicast HTTP/UDP)
         │
         ▼
  ┌─────────────────────────────────┐
  │  Linux Server                   │
  │                                 │
  │  ffmpeg (channel 1) ──────────► 239.1.1.1:1234  ──► Switch ──► Client A
  │  ffmpeg (channel 2) ──────────► 239.1.1.2:1234  ──►        ──► Client B
  │  ffmpeg (channel N) ──────────► 239.1.1.N:1234  ──►        ──► Client C
  │                                 │
  │  (systemd manages each process) │
  └─────────────────────────────────┘
```
