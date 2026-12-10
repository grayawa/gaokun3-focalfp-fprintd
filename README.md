# focalfp-fprintd

Drop-in `net.reactivated.Fprint` D-Bus daemon for the **FocalTech FTE7001**
(FT9769 STM32 + FT9391 `40x196` capacitive sensor) on **Huawei MateBook E Go (`gaokun3`, SC8280XP)** running mainline Linux.

## Prerequisites

1. Kernel driver providing `/dev/gaokun3_fpcmd` (supports both `gaokun3-dev/linux` and `gaokun3/kernel` ABIs) or legacy `/dev/focaltech_fp`, and the OEM QSEE TA (`fingerpr.mbn`) installed at:
   - `/lib/firmware/qcom/sc8280xp/HUAWEI/gaokun3/fingerpr.mbn` (with `/lib/firmware/qcom/gaokun3/fingerpr.mbn` for `gaokun3/kernel`, and `/vendor/firmware/fingerpr.mbn` for `gaokun3-dev/linux` — `install.sh` links the latter automatically if found under `/lib/firmware`).
2. Upstream `fprintd` package installed (provides `pam_fprintd.so`, `fprintd-enroll`, `fprintd-verify`, and desktop settings integration):
   ```bash
   sudo oma install fprintd
   ```
3. Python 3 packages: `numpy`, `pillow`, `cryptography`, `dbus-python`, `PyGObject`.

## Installation

Installs the daemon under `/usr/local/lib/focalfp-fprintd/` and overrides `fprintd.service` via a systemd drop-in (`/etc/systemd/system/fprintd.service.d/focalfp.conf`) so system package upgrades do not clobber it:

```bash
sudo ./install.sh
```

## Usage

```bash
# Enroll a finger (10 touches; default right-index-finger)
fprintd-enroll
fprintd-enroll -f left-thumb

# Verify
fprintd-verify

# List / delete enrolled fingers
fprintd-list "$USER"
fprintd-delete "$USER"
```

Templates are stored root-only (`0600`) in `/var/lib/focalfp/<username>/<finger>.npz`.

## PAM Configuration (AOSC OS / KDE)

Add `auth sufficient pam_fprintd.so` before `system-auth` / `system-login` / `pam_unix.so` in:
- `/etc/pam.d/sudo`
- `/etc/pam.d/kde` (lockscreen)
- `/etc/pam.d/polkit-1`
