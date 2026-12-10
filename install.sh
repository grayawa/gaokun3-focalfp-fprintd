#!/usr/bin/env bash
# Install focalfp-fprintd as a drop-in systemd override for fprintd.service
# (survives oma upgrade fprintd cleanly!).
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/usr/local/lib/focalfp-fprintd"

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0" >&2
    exit 1
fi

echo "[1/4] Installing focalfp-fprintd Python modules to ${INSTALL_DIR}..."
install -d -m 0755 "${INSTALL_DIR}"
install -m 0644 "${SRC_DIR}/focalfp_hw.py" "${INSTALL_DIR}/focalfp_hw.py"
install -m 0644 "${SRC_DIR}/focalfp_matcher.py" "${INSTALL_DIR}/focalfp_matcher.py"
install -m 0755 "${SRC_DIR}/focalfp_fprintd.py" "${INSTALL_DIR}/focalfp_fprintd.py"

install -d -m 0700 /var/lib/focalfp

# gaokun3-dev/linux reads the TA from /vendor/firmware/fingerpr.mbn by default;
# link it automatically if the firmware already exists under /lib/firmware.
if [[ ! -e /vendor/firmware/fingerpr.mbn ]]; then
    for fw_src in \
        /lib/firmware/qcom/sc8280xp/HUAWEI/gaokun3/fingerpr.mbn \
        /lib/firmware/qcom/gaokun3/fingerpr.mbn; do
        if [[ -r "${fw_src}" ]]; then
            echo "Linking /vendor/firmware/fingerpr.mbn -> ${fw_src}..."
            install -d -m 0755 /vendor/firmware
            ln -sfn "${fw_src}" /vendor/firmware/fingerpr.mbn
            break
        fi
    done
fi

echo "[2/4] Creating systemd drop-in override for fprintd.service..."
install -d -m 0755 /etc/systemd/system/fprintd.service.d
cat > /etc/systemd/system/fprintd.service.d/focalfp.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/bin/python3 /usr/local/lib/focalfp-fprintd/focalfp_fprintd.py
Environment=PYTHONUNBUFFERED=1
# focalfp-fprintd needs /dev/gaokun3_fpcmd (or legacy /dev/focaltech_fp), /var/lib/focalfp, and Python ctypes/numpy
DeviceAllow=/dev/gaokun3_fpcmd rw
DeviceAllow=/dev/focaltech_fp rw
ReadWritePaths=/var/lib/focalfp
PrivateDevices=no
MemoryDenyWriteExecute=no
SystemCallFilter=
ProtectSystem=strict
RestrictAddressFamilies=AF_UNIX
EOF

echo "[3/4] Reloading systemd and restarting fprintd.service..."
systemctl daemon-reload
systemctl restart fprintd.service

echo "[4/4] Checking service status..."
systemctl --no-pager -l status fprintd.service | head -n 20
echo ""
echo "Done! You can now enroll your fingerprint with:"
echo "  fprintd-enroll"
echo "and test verification with:"
echo "  fprintd-verify"
