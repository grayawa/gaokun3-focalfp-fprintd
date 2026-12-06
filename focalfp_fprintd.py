#!/usr/bin/env python3
"""
focalfp-fprintd: Drop-in net.reactivated.Fprint D-Bus daemon for the
FocalTech FTE7001 (/dev/focaltech_fp) fingerprint sensor on Huawei MateBook E Go.

Compatible with upstream fprintd clients (fprintd-enroll, fprintd-verify,
fprintd-list, fprintd-delete), pam_fprintd.so (sudo, sddm, polkit, lockscreen),
and KDE Plasma / GNOME Settings fingerprint UI.
"""
import logging
import os
import pwd
import re
import signal
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib
import numpy as np

from focalfp_hw import FocalFPDevice
from focalfp_matcher import enhance_image, is_match, match_against_templates

BUS_NAME = "net.reactivated.Fprint"
MANAGER_PATH = "/net/reactivated/Fprint/Manager"
MANAGER_IFACE = "net.reactivated.Fprint.Manager"
DEVICE_PATH = "/net/reactivated/Fprint/Device/0"
DEVICE_IFACE = "net.reactivated.Fprint.Device"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

STORAGE_DIR = "/var/lib/focalfp"
NUM_ENROLL_STAGES = 10

VALID_FINGERS = {
    "left-thumb",
    "left-index-finger",
    "left-middle-finger",
    "left-ring-finger",
    "left-little-finger",
    "right-thumb",
    "right-index-finger",
    "right-middle-finger",
    "right-ring-finger",
    "right-little-finger",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s focalfp-fprintd[%(process)d]: %(levelname)s: %(message)s",
)
log = logging.getLogger("focalfp-fprintd")


class FprintError(dbus.DBusException):
    def __init__(self, name: str, msg: str):
        self._dbus_error_name = f"net.reactivated.Fprint.Error.{name}"
        super().__init__(msg)


def _sanitize_user(username: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", username):
        raise FprintError("Invalid", f"Invalid username: {username!r}")
    return username


class TemplateStore:
    def __init__(self, base_dir: str = STORAGE_DIR):
        self.base_dir = base_dir
        os.makedirs(self.base_dir, mode=0o700, exist_ok=True)
        os.chmod(self.base_dir, 0o700)

    def _user_dir(self, username: str) -> str:
        return os.path.join(self.base_dir, _sanitize_user(username))

    def _finger_path(self, username: str, finger: str) -> str:
        if finger not in VALID_FINGERS:
            raise FprintError("Invalid", f"Invalid finger name: {finger!r}")
        return os.path.join(self._user_dir(username), f"{finger}.npz")

    def list_fingers(self, username: str) -> list[str]:
        udir = self._user_dir(username)
        if not os.path.isdir(udir):
            return []
        fingers = []
        for fname in sorted(os.listdir(udir)):
            if fname.endswith(".npz"):
                finger = fname[:-4]
                if finger in VALID_FINGERS:
                    fingers.append(finger)
        return fingers

    def save_finger(self, username: str, finger: str, templates: list[np.ndarray]):
        udir = self._user_dir(username)
        os.makedirs(udir, mode=0o700, exist_ok=True)
        os.chmod(udir, 0o700)
        dst = self._finger_path(username, finger)
        tmp = dst + ".tmp.npz"
        stack = np.stack([t.astype(np.float32) for t in templates], axis=0)
        np.savez_compressed(tmp, templates=stack)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        log.info("Saved %d templates for %s/%s -> %s", len(templates), username, finger, dst)

    def load_finger(self, username: str, finger: str) -> list[np.ndarray]:
        path = self._finger_path(username, finger)
        if not os.path.isfile(path):
            return []
        with np.load(path) as data:
            arr = data["templates"]
        return [arr[i].astype(np.float32) for i in range(arr.shape[0])]

    def delete_finger(self, username: str, finger: str):
        path = self._finger_path(username, finger)
        if os.path.isfile(path):
            os.unlink(path)
            log.info("Deleted %s/%s", username, finger)

    def delete_all(self, username: str):
        udir = self._user_dir(username)
        if not os.path.isdir(udir):
            return
        for finger in self.list_fingers(username):
            self.delete_finger(username, finger)


class FprintDevice(dbus.service.Object):
    def __init__(self, bus: dbus.SystemBus, store: TemplateStore):
        super().__init__(bus, DEVICE_PATH)
        self.bus = bus
        self.dbus_daemon = bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus")
        self.store = store
        self.hw = FocalFPDevice()

        self._claimed_by: str | None = None
        self._claimed_user: str | None = None
        self._op_mode: str | None = None  # None | "enroll" | "verify"
        self._cancel_ev = threading.Event()
        self._worker: threading.Thread | None = None
        self._hw_lock = threading.Lock()

        self._props = {
            "name": dbus.String("FocalTech FTE7001 Fingerprint Sensor"),
            "num-enroll-stages": dbus.Int32(NUM_ENROLL_STAGES),
            "scan-type": dbus.String("press"),
            "finger-present": dbus.Boolean(False),
            "finger-needed": dbus.Boolean(False),
        }

        # Watch bus disconnects so crashed clients auto-release claim
        bus.add_signal_receiver(
            self._on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
        )

    def _caller_uid_and_user(self, sender: str) -> tuple[int, str]:
        uid = int(self.dbus_daemon.GetConnectionUnixUser(sender, dbus_interface="org.freedesktop.DBus"))
        try:
            username = pwd.getpwuid(uid).pw_name
        except KeyError:
            raise FprintError("Invalid", f"Unknown UID {uid}")
        return uid, username

    def _resolve_target_user(self, requested: str, sender: str) -> str:
        uid, caller_user = self._caller_uid_and_user(sender)
        target = caller_user if not requested else requested
        _sanitize_user(target)
        if uid != 0 and target != caller_user:
            raise FprintError("PermissionDenied", "Cannot access another user's fingerprints")
        return target

    def _require_claim(self, sender: str):
        if self._claimed_by is None:
            raise FprintError("ClaimDevice", "Device must be claimed first")
        if self._claimed_by != sender:
            raise FprintError("AlreadyInUse", "Device is claimed by another client")

    def _set_prop(self, key: str, val):
        if self._props.get(key) != val:
            self._props[key] = val
            self.PropertiesChanged(DEVICE_IFACE, dbus.Dictionary({key: val}, signature="sv"), dbus.Array([], signature="s"))

    def _stop_worker(self):
        self._cancel_ev.set()
        w = self._worker
        if w is not None and w.is_alive():
            w.join(timeout=2.0)
        self._worker = None
        self._op_mode = None
        self._set_prop("finger-needed", dbus.Boolean(False))
        self._set_prop("finger-present", dbus.Boolean(False))

    def _on_name_owner_changed(self, name, old_owner, new_owner):
        if self._claimed_by and name == self._claimed_by and not new_owner:
            log.info("Client %s disconnected; auto-releasing claim", self._claimed_by)
            self._stop_worker()
            with self._hw_lock:
                self.hw.close()
            self._claimed_by = None
            self._claimed_user = None

    # ---- org.freedesktop.DBus.Properties ----

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name, property_name):
        if interface_name != DEVICE_IFACE or property_name not in self._props:
            raise dbus.DBusException(
                "org.freedesktop.DBus.Error.InvalidArgs",
                f"Unknown property {interface_name}.{property_name}",
            )
        return self._props[property_name]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name):
        if interface_name != DEVICE_IFACE:
            return dbus.Dictionary({}, signature="sv")
        return dbus.Dictionary(self._props, signature="sv")

    @dbus.service.method(PROPS_IFACE, in_signature="ssv", out_signature="")
    def Set(self, interface_name, property_name, value):
        raise dbus.DBusException("org.freedesktop.DBus.Error.PropertyReadOnly", "Properties are read-only")

    @dbus.service.signal(PROPS_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, interface_name, changed_properties, invalidated_properties):
        pass

    # ---- net.reactivated.Fprint.Device Signals ----

    @dbus.service.signal(DEVICE_IFACE, signature="s")
    def VerifyFingerSelected(self, finger_name):
        pass

    @dbus.service.signal(DEVICE_IFACE, signature="sb")
    def VerifyStatus(self, result, done):
        pass

    @dbus.service.signal(DEVICE_IFACE, signature="sb")
    def EnrollStatus(self, result, done):
        pass

    # ---- net.reactivated.Fprint.Device Methods ----

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="as", sender_keyword="sender")
    def ListEnrolledFingers(self, username, sender=None):
        target = self._resolve_target_user(str(username), sender)
        fingers = self.store.list_fingers(target)
        if not fingers:
            raise FprintError("NoEnrolledPrints", f"User {target} has no enrolled fingerprints")
        return dbus.Array(fingers, signature="s")

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFingers(self, username, sender=None):
        target = self._resolve_target_user(str(username), sender)
        self.store.delete_all(target)

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFingers2(self, sender=None):
        self._require_claim(sender)
        self.store.delete_all(self._claimed_user)

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFinger(self, finger_name, sender=None):
        self._require_claim(sender)
        self.store.delete_finger(self._claimed_user, str(finger_name))

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def Claim(self, username, sender=None):
        target = self._resolve_target_user(str(username), sender)
        if self._claimed_by is not None:
            if self._claimed_by == sender:
                return
            raise FprintError("AlreadyInUse", "Device is already claimed")
        try:
            with self._hw_lock:
                self.hw.open()
        except Exception as e:
            log.exception("Failed to open /dev/focaltech_fp")
            raise FprintError("Internal", f"Hardware open failed: {e}")
        self._claimed_by = sender
        self._claimed_user = target
        log.info("Device claimed by %s for user %s", sender, target)

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def Release(self, sender=None):
        self._require_claim(sender)
        self._stop_worker()
        with self._hw_lock:
            self.hw.close()
        log.info("Device released by %s (user %s)", sender, self._claimed_user)
        self._claimed_by = None
        self._claimed_user = None

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def EnrollStart(self, finger_name, sender=None):
        self._require_claim(sender)
        finger = str(finger_name)
        if finger not in VALID_FINGERS:
            raise FprintError("Invalid", f"Invalid finger name: {finger!r}")
        if self._op_mode is not None:
            raise FprintError("AlreadyInUse", f"Operation already active: {self._op_mode}")

        self._op_mode = "enroll"
        self._cancel_ev.clear()
        self._set_prop("finger-needed", dbus.Boolean(True))
        user = self._claimed_user
        log.info("EnrollStart user=%s finger=%s", user, finger)
        self._worker = threading.Thread(
            target=self._enroll_worker, args=(user, finger), daemon=True
        )
        self._worker.start()

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def EnrollStop(self, sender=None):
        self._require_claim(sender)
        if self._op_mode != "enroll":
            raise FprintError("NoActionInProgress", "No enrollment in progress")
        log.info("EnrollStop")
        self._stop_worker()

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def VerifyStart(self, finger_name, sender=None):
        self._require_claim(sender)
        finger = str(finger_name)
        if self._op_mode is not None:
            raise FprintError("AlreadyInUse", f"Operation already active: {self._op_mode}")

        user = self._claimed_user
        enrolled = self.store.list_fingers(user)
        if not enrolled:
            raise FprintError("NoEnrolledPrints", f"User {user} has no enrolled fingerprints")

        if finger == "any" or finger == "":
            target_fingers = enrolled
            selected = "any" if len(enrolled) > 1 else enrolled[0]
        else:
            if finger not in enrolled:
                raise FprintError("NoEnrolledPrints", f"Finger {finger} not enrolled for {user}")
            target_fingers = [finger]
            selected = finger

        self._op_mode = "verify"
        self._cancel_ev.clear()
        self._set_prop("finger-needed", dbus.Boolean(True))
        log.info("VerifyStart user=%s requested=%s targets=%s", user, finger, target_fingers)

        # Emit VerifyFingerSelected *after* VerifyStart returns its D-Bus reply,
        # otherwise pam_fprintd drops it as "Unexpected VerifyFingerSelected"
        # before its verify_started_cb runs and shows no prompt in sudo.
        def _emit_selected(sel=selected):
            if self._op_mode == "verify":
                self.VerifyFingerSelected(dbus.String(sel))
            return False

        GLib.timeout_add(15, _emit_selected)

        self._worker = threading.Thread(
            target=self._verify_worker, args=(user, target_fingers), daemon=True
        )
        self._worker.start()

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def VerifyStop(self, sender=None):
        self._require_claim(sender)
        if self._op_mode != "verify":
            raise FprintError("NoActionInProgress", "No verification in progress")
        log.info("VerifyStop")
        self._stop_worker()

    # ---- Background Workers ----

    def _emit_enroll(self, status: str, done: bool):
        def _cb():
            if done:
                self._set_prop("finger-needed", dbus.Boolean(False))
                self._set_prop("finger-present", dbus.Boolean(False))
            self.EnrollStatus(dbus.String(status), dbus.Boolean(done))
            return False
        GLib.idle_add(_cb)

    def _emit_verify(self, status: str, done: bool):
        def _cb():
            if done:
                self._set_prop("finger-needed", dbus.Boolean(False))
                self._set_prop("finger-present", dbus.Boolean(False))
            self.VerifyStatus(dbus.String(status), dbus.Boolean(done))
            return False
        GLib.idle_add(_cb)

    def _enroll_worker(self, username: str, finger: str):
        templates: list[np.ndarray] = []
        try:
            while len(templates) < NUM_ENROLL_STAGES and not self._cancel_ev.is_set():
                with self._hw_lock:
                    raw = self.hw.wait_and_capture(
                        timeout_s=0, cancel_check=self._cancel_ev.is_set
                    )
                if raw is None or self._cancel_ev.is_set():
                    return

                norm, _, q = enhance_image(raw)
                if not q["good"]:
                    log.info("Enroll poor quality: %s", q)
                    self._emit_enroll("enroll-retry-scan", False)
                    time.sleep(0.30)
                    continue

                templates.append(norm)
                log.info(
                    "Enroll stage %d/%d passed (span=%.1f cov=%.2f)",
                    len(templates), NUM_ENROLL_STAGES, q["span"], q["coverage"],
                )
                if len(templates) < NUM_ENROLL_STAGES:
                    self._emit_enroll("enroll-stage-passed", False)
                    # Wait briefly for finger lift / debounce
                    self._cancel_ev.wait(0.35)
                else:
                    self.store.save_finger(username, finger, templates)
                    self._emit_enroll("enroll-completed", True)
                    return
        except Exception:
            log.exception("Enroll worker failed")
            if not self._cancel_ev.is_set():
                self._emit_enroll("enroll-unknown-error", True)

    def _verify_worker(self, username: str, target_fingers: list[str]):
        try:
            # Preload templates for fast matching
            bank: list[tuple[str, list[np.ndarray]]] = []
            for f in target_fingers:
                tpls = self.store.load_finger(username, f)
                if tpls:
                    bank.append((f, tpls))
            if not bank:
                self._emit_verify("verify-unknown-error", True)
                return

            while not self._cancel_ev.is_set():
                with self._hw_lock:
                    raw = self.hw.wait_and_capture(
                        timeout_s=0, cancel_check=self._cancel_ev.is_set
                    )
                if raw is None or self._cancel_ev.is_set():
                    return

                t0 = time.monotonic()
                norm, _, q = enhance_image(raw)
                if not q["good"]:
                    log.info("Verify poor quality: %s", q)
                    self._emit_verify("verify-retry-scan", False)
                    self._cancel_ev.wait(0.30)
                    continue

                best_finger = None
                best_res = None
                for fname, tpls in bank:
                    res = match_against_templates(norm, tpls, allow_flip180=False)
                    if res is not None and (best_res is None or res["score"] > best_res["score"]):
                        best_res = res
                        best_finger = fname

                dt = (time.monotonic() - t0) * 1000.0
                matched = is_match(best_res)
                log.info(
                    "Verify user=%s finger=%s -> %s (score=%.3f ncc=%.3f pmed=%.3f orient=%.3f %.0fms)",
                    username,
                    best_finger,
                    "MATCH" if matched else "NO-MATCH",
                    best_res["score"] if best_res else -1.0,
                    best_res["ncc"] if best_res else -1.0,
                    best_res["patch_med"] if best_res else -1.0,
                    best_res["orient"] if best_res else -1.0,
                    dt,
                )
                self._emit_verify("verify-match" if matched else "verify-no-match", True)
                return
        except Exception:
            log.exception("Verify worker failed")
            if not self._cancel_ev.is_set():
                self._emit_verify("verify-unknown-error", True)


class FprintManager(dbus.service.Object):
    def __init__(self, bus: dbus.SystemBus, device_path: str):
        super().__init__(bus, MANAGER_PATH)
        self.device_path = dbus.ObjectPath(device_path)

    @dbus.service.method(MANAGER_IFACE, in_signature="", out_signature="ao")
    def GetDevices(self):
        return dbus.Array([self.device_path], signature="o")

    @dbus.service.method(MANAGER_IFACE, in_signature="", out_signature="o")
    def GetDefaultDevice(self):
        return self.device_path


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    name = dbus.service.BusName(BUS_NAME, bus, do_not_queue=True)
    _ = name

    store = TemplateStore(STORAGE_DIR)
    device = FprintDevice(bus, store)
    manager = FprintManager(bus, DEVICE_PATH)
    _ = (device, manager)

    loop = GLib.MainLoop()

    def _handle_sig(signum, _frame):
        log.info("Received signal %d, shutting down", signum)
        device._stop_worker()
        device.hw.close()
        loop.quit()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    log.info("focalfp-fprintd ready on system bus (%s)", BUS_NAME)
    loop.run()


if __name__ == "__main__":
    main()
