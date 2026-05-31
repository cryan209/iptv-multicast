#!/usr/bin/env bash
# pxe/build_image.sh — Build Alpine Linux netboot apkovl for the IPTV client
#
# Creates an Alpine overlay (apkovl) that:
#   • Installs mpv, python3, VAAPI/Mesa (AMD hardware decode), and our client
#   • Configures auto-login on TTY1 → launches iptv_client.py
#   • Leaves TTY2-6 as normal login prompts (shell escape hatch)
#
# The apkovl is a .tar.gz extracted by Alpine at boot over /etc.
# Packages are fetched from Alpine repos on first boot (~2-3 min on LAN).
#
# Usage:
#   bash pxe/build_image.sh [--http-root /srv/pxe-http] [--server-ip 192.168.1.10]
#                           [--alpine-version 3.21] [--hostname iptv-client]

set -euo pipefail

ALPINE_VERSION="${ALPINE_VERSION:-3.21}"
HTTP_ROOT="${HTTP_ROOT:-/srv/pxe-http}"
SERVER_IP="${SERVER_IP:-}"          # IPTV server IP; auto-detected if empty
CLIENT_HOSTNAME="${CLIENT_HOSTNAME:-iptv-client}"
IPTV_USER="${IPTV_USER:-iptv}"

while [[ $# -gt 0 ]]; do
    case $1 in
        --http-root)       HTTP_ROOT="$2";       shift 2 ;;
        --server-ip)       SERVER_IP="$2";       shift 2 ;;
        --alpine-version)  ALPINE_VERSION="$2";  shift 2 ;;
        --hostname)        CLIENT_HOSTNAME="$2"; shift 2 ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
STAGING="$(mktemp -d)"
APKOVL_OUT="$SCRIPT_DIR/iptv-client.apkovl.tar.gz"

trap 'rm -rf "$STAGING"' EXIT

# Auto-detect server IP if not provided
if [[ -z "$SERVER_IP" ]]; then
    SERVER_IP="$(ip route get 8.8.8.8 2>/dev/null | awk '/src/{print $7; exit}')"
    if [[ -z "$SERVER_IP" ]]; then
        echo "Cannot detect server IP — pass --server-ip <ip>" >&2; exit 1
    fi
fi

echo "=== IPTV client apkovl builder ==="
echo "  Alpine version  : $ALPINE_VERSION"
echo "  Server IP       : $SERVER_IP"
echo "  Client hostname : $CLIENT_HOSTNAME"
echo "  Output          : $APKOVL_OUT"
echo

# ── /etc/hostname ─────────────────────────────────────────────────────────────
mkdir -p "$STAGING/etc"
echo "$CLIENT_HOSTNAME" > "$STAGING/etc/hostname"

# ── /etc/iptv-server — fallback base URL if multicast beacon is blocked ───────
echo "http://${SERVER_IP}:8765" > "$STAGING/etc/iptv-server"

# ── /etc/hosts ───────────────────────────────────────────────────────────────
cat > "$STAGING/etc/hosts" <<EOF
127.0.0.1  localhost
127.0.1.1  $CLIENT_HOSTNAME
$SERVER_IP  iptv-server
EOF

# ── /etc/network/interfaces (DHCP on all interfaces) ─────────────────────────
mkdir -p "$STAGING/etc/network"
cat > "$STAGING/etc/network/interfaces" <<EOF
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
    hostname $CLIENT_HOSTNAME
EOF

# ── /etc/apk/world (packages to install on first boot) ───────────────────────
mkdir -p "$STAGING/etc/apk"
cat > "$STAGING/etc/apk/world" <<EOF
alpine-base
mpv
python3
alsa-utils
mesa-va-gallium
mesa-dri-gallium
EOF
# No Xorg — mpv runs in DRM/KMS mode (--vo=drm) directly on the framebuffer.

# ── /etc/apk/repositories ────────────────────────────────────────────────────
cat > "$STAGING/etc/apk/repositories" <<EOF
http://dl-cdn.alpinelinux.org/alpine/v${ALPINE_VERSION}/main
http://dl-cdn.alpinelinux.org/alpine/v${ALPINE_VERSION}/community
EOF

# ── /etc/inittab — auto-login on TTY1, normal prompts on TTY2-6 ──────────────
cat > "$STAGING/etc/inittab" <<EOF
# IPTV kiosk
# tty1 runs the client directly so mpv has a VT context for DRM master.
# Use Alt+F2 for a shell.
tty1::respawn:/usr/bin/python3 /usr/local/bin/iptv_client.py
tty2::respawn:/sbin/getty -L 0 tty2 linux
tty3::respawn:/sbin/getty -L 0 tty3 linux
::sysinit:/sbin/openrc sysinit
::sysinit:/sbin/openrc boot
::wait:/sbin/openrc default
::ctrlaltdel:/sbin/reboot
::shutdown:/sbin/openrc shutdown
EOF

# ── /etc/motd ────────────────────────────────────────────────────────────────
cat > "$STAGING/etc/motd" <<EOF

  IPTV Thin Client
  ─────────────────
  Alt+F1  : Return to kiosk (mpv)
  Alt+F2  : Shell (this terminal)

  iptv_client.py --help  for client options
  /etc/init.d/iptv-client {start|stop|restart}

EOF

# ── /etc/profile.d/iptv.sh — environment for the iptv user ──────────────────
mkdir -p "$STAGING/etc/profile.d"
cat > "$STAGING/etc/profile.d/iptv.sh" <<EOF
export PATH="/usr/local/bin:\$PATH"
export IPTV_SERVER_IP="$SERVER_IP"
# VAAPI — prefer AMD
export LIBVA_DRIVER_NAME=radeonsi
EOF

# ── OpenRC services ───────────────────────────────────────────────────────────
mkdir -p "$STAGING/etc/init.d"
cp "$SCRIPT_DIR/overlay/etc/init.d/iptv-modloop" "$STAGING/etc/init.d/iptv-modloop"
chmod +x "$STAGING/etc/init.d/iptv-modloop"
cp "$SCRIPT_DIR/overlay/etc/init.d/iptv-client" "$STAGING/etc/init.d/iptv-client"
chmod +x "$STAGING/etc/init.d/iptv-client"

# ── Enable services ───────────────────────────────────────────────────────────
# iptv-modloop runs via OpenRC; iptv-client is launched from inittab on TTY1
# so mpv gets a proper VT context for DRM master.
mkdir -p "$STAGING/etc/runlevels/default"
ln -sf "/etc/init.d/iptv-modloop" "$STAGING/etc/runlevels/default/iptv-modloop"

# ── Install our Python client + Lua (pre-staged; apk will add mpv/python3) ───
mkdir -p "$STAGING/usr/local/bin"
cp "$REPO_DIR/iptv_client.py" "$STAGING/usr/local/bin/iptv_client.py"
chmod +x "$STAGING/usr/local/bin/iptv_client.py"

# ── /etc/local.d/10-iptv-setup.start — run once after packages installed ─────
mkdir -p "$STAGING/etc/local.d"
chmod +x "$STAGING/etc/local.d/.keep" 2>/dev/null || true

# ── Pack the apkovl ──────────────────────────────────────────────────────────
echo "Packing apkovl…"
(cd "$STAGING" && tar czf "$APKOVL_OUT" .)
echo "  Written: $APKOVL_OUT ($(du -sh "$APKOVL_OUT" | cut -f1))"

# ── Copy to HTTP root if it exists ───────────────────────────────────────────
if [[ -d "$HTTP_ROOT" ]]; then
    cp "$APKOVL_OUT" "$HTTP_ROOT/"
    echo "  Copied to $HTTP_ROOT/"
fi

# ── Download Alpine netboot files ────────────────────────────────────────────
ALPINE_MIRROR="https://dl-cdn.alpinelinux.org/alpine/v${ALPINE_VERSION}/releases/x86_64"
NETBOOT_DIR="$HTTP_ROOT/alpine"
mkdir -p "$NETBOOT_DIR"

echo
echo "Downloading Alpine ${ALPINE_VERSION} netboot files…"
for f in vmlinuz-lts initramfs-lts modloop-lts; do
    dest="$NETBOOT_DIR/$f"
    if [[ -f "$dest" ]]; then
        echo "  $f already present, skipping"
    else
        echo "  Fetching $f…"
        wget -q --show-progress -O "$dest" "$ALPINE_MIRROR/netboot/$f" || \
            echo "  warn: could not fetch $f (check network / Alpine version)"
    fi
done

echo
echo "=== Done ==="
echo
echo "Boot config:"
echo "  Kernel    : $HTTP_ROOT/alpine/vmlinuz-lts"
echo "  Initramfs : $HTTP_ROOT/alpine/initramfs-lts"
echo "  Modloop   : http://$SERVER_IP:8766/alpine/modloop-lts"
echo "  Apkovl    : http://$SERVER_IP:8766/iptv-client.apkovl.tar.gz"
echo
echo "Update boot.ipxe with these URLs if you changed SERVER_IP."
