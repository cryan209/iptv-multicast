#!/usr/bin/env bash
# pxe/setup_server.sh — Configure TFTP + HTTP PXE server on the IPTV server
#
# Installs dnsmasq (TFTP-only mode) and sets up nginx or a systemd socket
# to serve the PXE boot files.  Run as root on the IPTV server.
#
# Usage:
#   sudo bash pxe/setup_server.sh [--tftp-root /srv/tftp] [--http-root /srv/pxe-http]
#
# After this runs:
#   1. Copy Alpine netboot files into $TFTP_ROOT/alpine/
#   2. Run pxe/build_image.sh to generate the client apkovl
#   3. Thin clients PXE-boot and auto-start iptv_client.py

set -euo pipefail

TFTP_ROOT="${TFTP_ROOT:-/srv/tftp}"
HTTP_ROOT="${HTTP_ROOT:-/srv/pxe-http}"
HTTP_PORT="${HTTP_PORT:-8766}"  # separate from iptv_multicast.py's serve port

while [[ $# -gt 0 ]]; do
    case $1 in
        --tftp-root) TFTP_ROOT="$2"; shift 2 ;;
        --http-root) HTTP_ROOT="$2"; shift 2 ;;
        --http-port) HTTP_PORT="$2"; shift 2 ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

if [[ $EUID -ne 0 ]]; then
    echo "Run as root (sudo $0)" >&2; exit 1
fi

echo "=== IPTV PXE server setup ==="
echo "  TFTP root : $TFTP_ROOT"
echo "  HTTP root : $HTTP_ROOT"
echo "  HTTP port : $HTTP_PORT"
echo

# ── Install packages ──────────────────────────────────────────────────────────
if command -v apt-get &>/dev/null; then
    apt-get install -y dnsmasq nginx
elif command -v dnf &>/dev/null; then
    dnf install -y dnsmasq nginx
else
    echo "Unsupported package manager — install dnsmasq and nginx manually." >&2
fi

# ── Directory layout ─────────────────────────────────────────────────────────
mkdir -p "$TFTP_ROOT/alpine"
mkdir -p "$HTTP_ROOT"

# ── dnsmasq: TFTP-only (no DHCP — assumes existing DHCP server) ─────────────
DNSMASQ_CONF=/etc/dnsmasq.d/iptv-pxe.conf
cat > "$DNSMASQ_CONF" <<EOF
# IPTV PXE — TFTP only (DHCP handled by existing server)
enable-tftp
tftp-root=$TFTP_ROOT

# Point DHCP option 66/67 via your existing DHCP server to this host,
# or uncomment below to enable dnsmasq DHCP on a dedicated interface.
# dhcp-range=192.168.10.100,192.168.10.200,12h
# dhcp-boot=ipxe/ipxe.efi,,$(hostname -I | awk '{print $1}')

# Once iPXE is running, chainload our boot script
dhcp-userclass=set:ipxe,iPXE
dhcp-boot=tag:ipxe,http://$(hostname -I | awk '{print $1}'):${HTTP_PORT}/boot.ipxe
EOF

echo "Written $DNSMASQ_CONF"

# ── nginx: serve HTTP boot files ─────────────────────────────────────────────
NGINX_CONF=/etc/nginx/conf.d/iptv-pxe.conf
cat > "$NGINX_CONF" <<EOF
server {
    listen ${HTTP_PORT};
    root   $HTTP_ROOT;
    autoindex on;

    location / {
        try_files \$uri \$uri/ =404;
    }
}
EOF

echo "Written $NGINX_CONF"

# ── iPXE chainload stub in TFTP root ─────────────────────────────────────────
# Download iPXE if not already present
if [[ ! -f "$TFTP_ROOT/ipxe/ipxe.pxe" ]]; then
    mkdir -p "$TFTP_ROOT/ipxe"
    echo "Downloading iPXE binaries…"
    IPXE_BASE="https://boot.ipxe.org"
    wget -q -O "$TFTP_ROOT/ipxe/ipxe.pxe"  "$IPXE_BASE/ipxe.pxe"
    wget -q -O "$TFTP_ROOT/ipxe/ipxe.efi"  "$IPXE_BASE/ipxe.efi"
    echo "  iPXE downloaded to $TFTP_ROOT/ipxe/"
fi

# ── Symlink boot.ipxe into HTTP root ─────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ln -sf "$SCRIPT_DIR/boot.ipxe" "$HTTP_ROOT/boot.ipxe"
echo "Symlinked boot.ipxe → $HTTP_ROOT/boot.ipxe"

# ── Symlink apkovl into HTTP root (built by build_image.sh) ──────────────────
ln -sf "$SCRIPT_DIR/iptv-client.apkovl.tar.gz" "$HTTP_ROOT/iptv-client.apkovl.tar.gz" 2>/dev/null || true

# ── Restart services ─────────────────────────────────────────────────────────
systemctl enable --now dnsmasq
systemctl reload-or-restart dnsmasq
systemctl enable --now nginx
systemctl reload-or-restart nginx

echo
echo "=== Done ==="
echo
echo "Next steps:"
echo "  1. Run: bash pxe/build_image.sh --http-root $HTTP_ROOT --server-ip \$(hostname -I | awk '{print \$1}')"
echo "  2. Configure your DHCP server:"
echo "       option 66 (TFTP server) = $(hostname -I | awk '{print $1}')"
echo "       option 67 (boot file)   = ipxe/ipxe.pxe   (BIOS)"
echo "       option 67 (boot file)   = ipxe/ipxe.efi    (UEFI)"
echo "  3. Power on the thin client — it should boot Alpine automatically."
