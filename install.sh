#!/usr/bin/env bash
# install.sh — Set up IPTV multicast prerequisites on Ubuntu/Debian
# Run as root: sudo bash install.sh
set -euo pipefail

RED='\033[31m'; GREEN='\033[32m'; YELLOW='\033[33m'; BOLD='\033[1m'; RESET='\033[0m'

info()    { echo -e "${BOLD}==>${RESET} $*"; }
success() { echo -e "${GREEN}  ✓${RESET} $*"; }
warn()    { echo -e "${YELLOW}  !${RESET} $*"; }
die()     { echo -e "${RED}  ✗ $*${RESET}" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Please run as root: sudo bash install.sh"

# ── 1. Install dependencies ──────────────────────────────────────────────────
info "Installing dependencies"
apt-get update -qq
apt-get install -y --no-install-recommends ffmpeg python3 python3-pip iproute2 net-tools
success "ffmpeg $(ffmpeg -version 2>&1 | head -1 | awk '{print $3}') installed"
success "python3 $(python3 --version | awk '{print $2}') installed"

# ── 2. Check multicast routing ───────────────────────────────────────────────
info "Checking multicast routing"

# Detect default network interface
DEFAULT_IFACE=$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')
if [[ -z "$DEFAULT_IFACE" ]]; then
    warn "Could not detect default network interface automatically."
    read -rp "Enter your network interface name (e.g. eth0, ens18): " DEFAULT_IFACE
fi
success "Using interface: $DEFAULT_IFACE"

# Check if multicast route exists
if ip route show | grep -q "^224\.0\.0\.0"; then
    success "Multicast route already present"
else
    warn "No multicast route found. Adding 239.0.0.0/8 via $DEFAULT_IFACE"
    ip route add 239.0.0.0/8 dev "$DEFAULT_IFACE" 2>/dev/null || true

    # Persist across reboots via /etc/network/interfaces.d or rc.local
    ROUTE_FILE="/etc/network/if-up.d/multicast-route"
    cat > "$ROUTE_FILE" <<EOF
#!/bin/sh
# Added by iptv_multicast install.sh
ip route add 239.0.0.0/8 dev $DEFAULT_IFACE 2>/dev/null || true
EOF
    chmod +x "$ROUTE_FILE"
    success "Multicast route persisted to $ROUTE_FILE"
fi

# ── 3. Sysctl tuning ─────────────────────────────────────────────────────────
info "Tuning kernel parameters for multicast streaming"

SYSCTL_FILE="/etc/sysctl.d/99-iptv-multicast.conf"
cat > "$SYSCTL_FILE" <<'EOF'
# IPTV multicast streaming tuning
# Increase UDP receive/send buffer sizes
net.core.rmem_max = 26214400
net.core.wmem_max = 26214400
net.core.rmem_default = 1048576
net.core.wmem_default = 1048576
# Allow multicast
net.ipv4.conf.all.mc_forwarding = 0
EOF

sysctl -p "$SYSCTL_FILE" -q
success "Kernel parameters applied"

# ── 4. Create service user ───────────────────────────────────────────────────
info "Setting up service user"
if id "iptv" &>/dev/null; then
    success "User 'iptv' already exists"
else
    useradd --system --no-create-home --shell /usr/sbin/nologin iptv
    success "Created system user 'iptv'"
fi

# ── 5. Create directories ────────────────────────────────────────────────────
info "Creating directories"
mkdir -p /opt/iptv-multicast /var/log/iptv-multicast
chown iptv:iptv /opt/iptv-multicast /var/log/iptv-multicast
success "/opt/iptv-multicast and /var/log/iptv-multicast created"

# ── 6. Copy script ───────────────────────────────────────────────────────────
SCRIPT_SRC="$(dirname "$0")/iptv_multicast.py"
if [[ -f "$SCRIPT_SRC" ]]; then
    cp "$SCRIPT_SRC" /opt/iptv-multicast/iptv_multicast.py
    chmod +x /opt/iptv-multicast/iptv_multicast.py
    success "iptv_multicast.py installed to /opt/iptv-multicast/"
else
    warn "iptv_multicast.py not found next to install.sh — copy it manually to /opt/iptv-multicast/"
fi

# ── 7. Firewall hint ─────────────────────────────────────────────────────────
echo ""
info "Firewall"
if command -v ufw &>/dev/null && ufw status | grep -q "Status: active"; then
    warn "ufw is active. Multicast is link-local, but if needed:"
    echo "      sudo ufw allow proto udp to 239.0.0.0/8"
else
    success "No active ufw detected — should be fine for LAN multicast"
fi

# ── Done ─────────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}${BOLD}Installation complete!${RESET}"
echo ""
echo "Next steps:"
echo "  1. Copy your M3U file to /opt/iptv-multicast/"
echo "  2. Run channel selector:"
echo "       python3 /opt/iptv-multicast/iptv_multicast.py select -m /opt/iptv-multicast/playlist.m3u"
echo "  3. Generate service files:"
echo "       python3 /opt/iptv-multicast/iptv_multicast.py generate"
echo "  4. Deploy:"
echo "       sudo bash multicast_output/deploy.sh"
echo ""
