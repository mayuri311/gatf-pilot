#!/usr/bin/env bash
# Install the edge pipeline as a systemd service so the Jetson runs on its own:
# starts at boot, retries until the cameras and SSD are up, stops in order.
#
#   sudo deploy/jetson/install.sh              # install + enable + start
#   sudo deploy/jetson/install.sh --headless   # also boot to console (frees the desktop's RAM)
#   sudo deploy/jetson/install.sh --no-start   # install + enable, start on next boot
#
# Safe to re-run: it overwrites its own files and nothing else. It never edits
# /etc/fstab - if the SSD entry is missing it prints the line to add and stops.
set -euo pipefail

UNIT=gatf-pipeline
MOUNT="${GATF_MOUNT:-/mnt/validation}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="$REPO/deploy/jetson"

HEADLESS=0
START=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --headless) HEADLESS=1 ;;
        --no-start) START=0 ;;
        -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

if [[ $EUID -ne 0 || -z "${SUDO_USER:-}" || "$SUDO_USER" == root ]]; then
    echo "Run with sudo from the account that owns the repo: sudo $0" >&2
    exit 1
fi
RUN_USER="$SUDO_USER"
as_user() { sudo -u "$RUN_USER" -H "$@"; }

step() { printf '\n\033[1m%s\033[0m\n' "$*"; }
render() {  # render <template> <dest>
    sed -e "s|@USER@|$RUN_USER|g" -e "s|@REPO@|$REPO|g" -e "s|@MOUNT@|$MOUNT|g" "$1" > "$2"
}

# --- 1. the SSD must be in fstab with nofail ------------------------------------
step "Checking /etc/fstab for $MOUNT"
fstab_opts="$(findmnt --fstab -no OPTIONS --mountpoint "$MOUNT" 2>/dev/null || true)"
if [[ -z "$fstab_opts" ]] || [[ ",$fstab_opts," != *",nofail,"* ]]; then
    uuid="$(cd "$REPO" && as_user python3 -m scripts.video.config --drive-uuid 2>/dev/null || echo '<drive-uuid>')"
    fstype="$(lsblk -no FSTYPE "/dev/disk/by-uuid/$uuid" 2>/dev/null || echo ext4)"
    echo "  $MOUNT needs an fstab entry with 'nofail' (so a dead SSD can't hang boot)."
    [[ -n "$fstab_opts" ]] && echo "  Current options: $fstab_opts"
    echo "  Add or replace it with:"
    echo
    echo "    UUID=$uuid  $MOUNT  ${fstype:-ext4}  defaults,nofail,x-systemd.device-timeout=15s  0  2"
    echo
    echo "  then: sudo mkdir -p $MOUNT && sudo systemctl daemon-reload && sudo mount $MOUNT"
    echo "  and re-run this installer."
    exit 1
fi
echo "  ok ($fstab_opts)"

# --- 2. unit ----------------------------------------------------------------------
step "Installing /etc/systemd/system/$UNIT.service"
render "$HERE/gatf-pipeline.service" "/etc/systemd/system/$UNIT.service"
if command -v systemd-analyze >/dev/null; then
    systemd-analyze verify "/etc/systemd/system/$UNIT.service" 2>&1 | sed 's/^/  /' || true
fi

# --- 3. log rotation for the per-process logs on the SSD -----------------------------
step "Installing /etc/logrotate.d/$UNIT"
render "$HERE/logrotate.conf" "/etc/logrotate.d/$UNIT"
chmod 644 "/etc/logrotate.d/$UNIT"

# --- 4. journald: keep the journal across reboots, capped ---------------------------
step "Configuring journald (persistent, max 500 MB)"
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/gatf.conf <<'EOF'
# deploy/jetson/install.sh - keep pipeline logs across reboots, bounded
[Journal]
Storage=persistent
SystemMaxUse=500M
EOF
systemctl restart systemd-journald

# --- 5. hardware watchdog: reboot if the kernel hangs -------------------------------
step "Enabling the hardware watchdog (reboot after 60 s hang)"
mkdir -p /etc/systemd/system.conf.d
cat > /etc/systemd/system.conf.d/gatf-watchdog.conf <<'EOF'
# deploy/jetson/install.sh - the board reboots itself if the kernel stops responding
[Manager]
RuntimeWatchdogSec=60
EOF
systemctl daemon-reexec

# --- 6. optional: boot to console -----------------------------------------------------
if (( HEADLESS )); then
    step "Setting the default boot target to console (multi-user.target)"
    systemctl set-default multi-user.target
    echo "  The desktop no longer starts at boot. Undo: sudo systemctl set-default graphical.target"
fi

# --- 7. preflight, then enable ----------------------------------------------------------
systemctl daemon-reload
if systemctl is-active --quiet "$UNIT"; then
    step "Service is running - restarting it on the new unit (graceful stop, up to 5 min)"
    systemctl restart "$UNIT"
else
    step "Preflight (as $RUN_USER)"
    if ! (cd "$REPO" && as_user env GATF_MOUNT="$MOUNT" scripts/run_pipeline.sh --check); then
        echo
        echo "Preflight failed. The service is installed and will be enabled, and it retries"
        echo "every 30 s - fix the FAIL lines above (or wait for the cameras to boot)."
    fi
    systemctl enable "$UNIT" >/dev/null
    (( START )) && systemctl start "$UNIT"
fi

step "Done"
echo "  status : systemctl status $UNIT"
echo "  logs   : journalctl -u $UNIT -f        (per process: $MOUNT/gatf/logs/)"
echo "  stop   : sudo systemctl stop $UNIT     (graceful, up to 5 min)"
echo "  restart: sudo systemctl restart $UNIT"
