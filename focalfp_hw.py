#!/usr/bin/env python3
"""
Hardware interface for FocalTech FTE7001 / FT9769 + FT9391 via QSEE
fingerpr.mbn on Huawei MateBook E Go (gaokun3).

Supports:
  - /dev/gaokun3_fpcmd  (gaokun3-dev/linux & gaokun3/kernel restricted QSEE transport)
  - /dev/focaltech_fp   (legacy raw QSEECOM bridge fallback)
"""
import ctypes
import fcntl
import os
import struct
import time
import numpy as np

_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2


def _IOC(d, t, nr, sz):
    return (d << _IOC_DIRSHIFT) | (ord(t) << _IOC_TYPESHIFT) | (nr << _IOC_NRSHIFT) | (sz << _IOC_SIZESHIFT)


def _IO(t, nr):
    return _IOC(_IOC_NONE, t, nr, 0)


def _IOW(t, nr, sz):
    return _IOC(_IOC_WRITE, t, nr, sz)


def _IOR(t, nr, sz):
    return _IOC(_IOC_READ, t, nr, sz)


def _IOWR(t, nr, sz):
    return _IOC(_IOC_READ | _IOC_WRITE, t, nr, sz)


FPCMD_DEV_PATH = "/dev/gaokun3_fpcmd"
LEGACY_DEV_PATH = "/dev/focaltech_fp"

FOCALFP_TA_CMD_SPI_MODE = 0x8023

SENSOR_W = 40
SENSOR_H = 196
SENSOR_PIXELS = SENSOR_W * SENSOR_H
SENSOR_RAW_BYTES = SENSOR_PIXELS * 2  # 15680 = 0x3d40

AES_KEY = bytes.fromhex("eb4aa01368d846470d2baee39d020fdf")
AES_IV = bytes.fromhex("d5aa36a54b7b1835f237d3f0c54549bb")

# gaokun3/kernel PR #4 uses GOODIX=0, FOCALTECH=1 (with IOC_GET_SENSOR + plaintext CAPTURE).
# gaokun3-dev/linux uses FOCALTECH=0, GOODIX=1 (no IOC_GET_SENSOR + AES-128-CBC CAPTURE).
GAOKUN3_FPCMD_SENSOR_GOODIX = 0
GAOKUN3_FPCMD_SENSOR_FOCALTECH = 1
GAOKUN3_DEV_SENSOR_FOCALTECH = 0


class _Gaokun3FpcmdCapture(ctypes.Structure):
    _fields_ = [
        ("image_bytes", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("user_ptr", ctypes.c_uint64),
    ]


FPCMD_IOC_LOAD = _IO("G", 0x00)
FPCMD_IOC_UNLOAD = _IO("G", 0x01)
FPCMD_IOC_INIT = _IO("G", 0x02)
FPCMD_IOC_PROBE = _IO("G", 0x03)
FPCMD_IOC_WAKE = _IO("G", 0x04)
FPCMD_IOC_CAPTURE = _IOWR("G", 0x05, ctypes.sizeof(_Gaokun3FpcmdCapture))
FPCMD_IOC_GET_FINGER_STATUS = _IOR("G", 0x06, ctypes.sizeof(ctypes.c_uint8))
FPCMD_IOC_SET_SENSOR = _IOW("G", 0x07, ctypes.sizeof(ctypes.c_uint32))
FPCMD_IOC_GET_SENSOR = _IOR("G", 0x08, ctypes.sizeof(ctypes.c_uint32))


class _FocalfpInfo(ctypes.Structure):
    _fields_ = [
        ("app_id", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("irq_count", ctypes.c_uint64),
        ("reserved", ctypes.c_uint64),
    ]


class _FocalfpTaCmd(ctypes.Structure):
    _fields_ = [
        ("cmd", ctypes.c_uint32),
        ("tx_len", ctypes.c_uint32),
        ("rx_len", ctypes.c_uint32),
        ("ta_status", ctypes.c_uint32),
        ("tx_buf", ctypes.c_uint64),
        ("rx_buf", ctypes.c_uint64),
    ]


class _FocalfpSpiXfer(ctypes.Structure):
    _fields_ = [
        ("tx_len", ctypes.c_uint32),
        ("rx_len", ctypes.c_uint32),
        ("delay_us", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("tx_buf", ctypes.c_uint64),
        ("rx_buf", ctypes.c_uint64),
    ]


IOC_GET_INFO = _IOR("F", 0x01, ctypes.sizeof(_FocalfpInfo))
IOC_TA_CMD = _IOWR("F", 0x03, ctypes.sizeof(_FocalfpTaCmd))
IOC_SPI_XFER = _IOWR("F", 0x04, ctypes.sizeof(_FocalfpSpiXfer))


def _bcc(data: bytes) -> int:
    v = 0
    for b in data:
        v ^= b
    return v


def _build_frame(cmd: int, payload: bytes = b"") -> bytes:
    body = struct.pack(">HB", 1 + len(payload), cmd) + payload
    return b"\x02" + body + bytes([_bcc(body)])


def _parse_frame(raw: bytes):
    if len(raw) < 5 or raw[0] != 0x02:
        return None
    plen = (raw[1] << 8) | raw[2]
    if plen == 0 or 3 + plen + 1 > len(raw):
        return None
    if _bcc(raw[1 : 3 + plen]) != raw[3 + plen]:
        return None
    return raw[3], raw[4 : 3 + plen]


class FocalFPDevice:
    def __init__(self, path: str | None = None):
        self._explicit_path = path
        self.path = path or (FPCMD_DEV_PATH if os.path.exists(FPCMD_DEV_PATH) else LEGACY_DEV_PATH)
        self.fd = -1
        self._use_fpcmd = False
        self._fpcmd_encrypted = False
        self._fpcmd_captured = False
        self._cipher = None

    def _get_legacy_cipher(self):
        if self._cipher is None:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            self._cipher = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV))
        return self._cipher

    def open(self):
        if self.fd >= 0:
            return
        if self._explicit_path is None:
            self.path = FPCMD_DEV_PATH if os.path.exists(FPCMD_DEV_PATH) else LEGACY_DEV_PATH
        self._use_fpcmd = os.path.basename(self.path) == os.path.basename(FPCMD_DEV_PATH)
        self.fd = os.open(self.path, os.O_RDWR)
        try:
            if self._use_fpcmd:
                # Auto-detect gaokun3/kernel PR #4 vs gaokun3-dev/linux ABI:
                # PR #4 exposes _IOR('G', 0x08, u32) GET_SENSOR, uses FOCALTECH=1,
                # and returns decrypted plaintext from CAPTURE.
                # gaokun3-dev/linux has no GET_SENSOR (0x08 is _IOW ARM_FDT -> ENOTTY),
                # uses FOCALTECH=0, and returns AES-128-CBC ciphertext from CAPTURE.
                probe_sensor = ctypes.c_uint32(0)
                try:
                    fcntl.ioctl(self.fd, FPCMD_IOC_GET_SENSOR, probe_sensor)
                    self._fpcmd_encrypted = False
                    sensor = ctypes.c_uint32(GAOKUN3_FPCMD_SENSOR_FOCALTECH)
                except OSError:
                    self._fpcmd_encrypted = True
                    sensor = ctypes.c_uint32(GAOKUN3_DEV_SENSOR_FOCALTECH)
                self._fpcmd_captured = False
                fcntl.ioctl(self.fd, FPCMD_IOC_SET_SENSOR, sensor)
                fcntl.ioctl(self.fd, FPCMD_IOC_LOAD)
                fcntl.ioctl(self.fd, FPCMD_IOC_INIT)
            else:
                self._set_spi_mode1()
                if not self.wake_mcu():
                    raise RuntimeError("Failed to wake FT9769 MCU")
        except Exception:
            self.close()
            raise

    def close(self):
        if self.fd >= 0:
            if self._use_fpcmd:
                try:
                    fcntl.ioctl(self.fd, FPCMD_IOC_UNLOAD)
                except OSError:
                    pass
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def _ta_cmd(self, cmd: int, tx: bytes = b"", rx_len: int = 0):
        c = _FocalfpTaCmd()
        c.cmd = cmd
        c.tx_len = len(tx)
        c.rx_len = rx_len
        tx_arr = (ctypes.c_uint8 * len(tx)).from_buffer_copy(tx) if tx else None
        rx_arr = (ctypes.c_uint8 * rx_len)() if rx_len else None
        c.tx_buf = ctypes.addressof(tx_arr) if tx_arr else 0
        c.rx_buf = ctypes.addressof(rx_arr) if rx_arr else 0
        fcntl.ioctl(self.fd, IOC_TA_CMD, c)
        return c.ta_status, bytes(rx_arr) if rx_arr else b""

    def _spi_xfer(self, tx: bytes = b"", rx_len: int = 0, delay_us: int = 0) -> bytes:
        x = _FocalfpSpiXfer()
        x.tx_len = len(tx)
        x.rx_len = rx_len
        x.delay_us = delay_us
        tx_arr = (ctypes.c_uint8 * len(tx)).from_buffer_copy(tx) if tx else None
        rx_arr = (ctypes.c_uint8 * rx_len)() if rx_len else None
        x.tx_buf = ctypes.addressof(tx_arr) if tx_arr else 0
        x.rx_buf = ctypes.addressof(rx_arr) if rx_arr else 0
        fcntl.ioctl(self.fd, IOC_SPI_XFER, x)
        return bytes(rx_arr) if rx_arr else b""

    def _set_spi_mode1(self):
        self._ta_cmd(FOCALFP_TA_CMD_SPI_MODE, tx=b"\x00\x00\x00", rx_len=0)

    def wake_mcu(self, retries: int = 5) -> bool:
        if self._use_fpcmd:
            try:
                fcntl.ioctl(self.fd, FPCMD_IOC_WAKE)
                return True
            except OSError:
                return False
        for _ in range(retries):
            self._spi_xfer(tx=b"\x00")
            time.sleep(0.020)
            rx = self._spi_xfer(tx=_build_frame(0x3A), rx_len=7, delay_us=5000)
            p = _parse_frame(rx)
            if p and p[0] == 0x04 and p[1] == b"\x55\xaa":
                return True
        return False

    def _sc_cmd(self, cmd: int, payload: bytes = b"", max_data: int = 0, delay_ms: int = 1):
        frame = _build_frame(cmd, payload)
        rx_len = max_data + 5
        for attempt in range(3):
            self._spi_xfer(tx=frame)
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            for _ in range(3):
                raw = self._spi_xfer(tx=b"", rx_len=rx_len)
                p = _parse_frame(raw)
                if p:
                    return p[0], p[1]
                time.sleep(0.010)
            if attempt < 2:
                self._set_spi_mode1()
                self.wake_mcu(retries=2)
        return None, b""

    def read_info(self, addr: int, length: int):
        return self._sc_cmd(0x88, bytes([addr, length]), max_data=length, delay_ms=1)

    def clear_finger_status(self):
        if self._use_fpcmd:
            if self._fpcmd_encrypted:
                if self._fpcmd_captured:
                    fcntl.ioctl(self.fd, FPCMD_IOC_INIT)
                    self._fpcmd_captured = False
            else:
                fcntl.ioctl(self.fd, FPCMD_IOC_WAKE)
            return
        self.read_info(0x1C, 1)

    def query_finger_ready(self) -> bool:
        if self._use_fpcmd:
            st = ctypes.c_uint8(0)
            fcntl.ioctl(self.fd, FPCMD_IOC_GET_FINGER_STATUS, st)
            return bool(st.value)
        st, data = self.read_info(0x1D, 1)
        return st == 0x04 and len(data) >= 1 and bool(data[0] & 0x01)

    def query_finger_present(self) -> bool:
        """Check raw finger presence via 0x8e 73 01 (0x05 = on, 0x06 = off)."""
        if self._use_fpcmd:
            return self.query_finger_ready()
        st, data = self._sc_cmd(0x8E, b"\x73\x01", max_data=1, delay_ms=1)
        return st == 0x04 and len(data) >= 1 and data[0] == 0x05

    def read_raw_image(self) -> np.ndarray:
        """Read pre-captured 16-bit raw image (returns 40x196 uint16 array, horizontal)."""
        if self._use_fpcmd:
            buf = (ctypes.c_uint8 * SENSOR_RAW_BYTES)()
            cap = _Gaokun3FpcmdCapture(
                image_bytes=SENSOR_RAW_BYTES,
                reserved=0,
                user_ptr=ctypes.addressof(buf),
            )
            fcntl.ioctl(self.fd, FPCMD_IOC_CAPTURE, cap)
            self._fpcmd_captured = True
            if self._fpcmd_encrypted:
                dec = self._get_legacy_cipher().decryptor()
                pt = dec.update(bytes(buf)) + dec.finalize()
                arr = np.frombuffer(pt, dtype="<u2").reshape(SENSOR_H, SENSOR_W).copy()
                arr[0, 0] = arr[0, 1]
                return arr.T  # shape (40, 196)
            arr = np.frombuffer(buf, dtype="<u2").reshape(SENSOR_H, SENSOR_W).copy()
            return arr.T  # shape (40, 196)

        sram_payload = struct.pack(">BBH", 0x34, 0x00, SENSOR_RAW_BYTES)
        raw_frame = b""
        for attempt in range(3):
            self._spi_xfer(tx=_build_frame(0x8B, sram_payload))
            time.sleep(0.020)
            raw_frame = self._spi_xfer(tx=b"", rx_len=SENSOR_RAW_BYTES + 5)
            if (len(raw_frame) == SENSOR_RAW_BYTES + 5 and raw_frame[0] == 0x02 and
                    _bcc(raw_frame[1:-1]) == raw_frame[-1]):
                break
            if attempt < 2:
                self.wake_mcu(retries=2)
        else:
            raise IOError(f"Failed to read 0x8b SRAM image (hdr={raw_frame[:8].hex(' ')})")

        dec = self._get_legacy_cipher().decryptor()
        pt = dec.update(raw_frame[4 : 4 + SENSOR_RAW_BYTES]) + dec.finalize()
        # Raw array is (196, 40) uint16 LE; transpose to (40, 196) horizontal orientation
        arr = np.frombuffer(pt, dtype="<u2").reshape(SENSOR_H, SENSOR_W).copy()
        # Fix hardware pixel-0 spike (replace with neighbor)
        arr[0, 0] = arr[0, 1]
        return arr.T  # shape (40, 196)

    def wait_and_capture(self, timeout_s: float = 15.0, cancel_check=None,
                         poll_interval_s: float = 0.030):
        """
        Clear stale flag, wait for STM32 finger-down auto-capture, then read image.
        Returns (40, 196) uint16 array or None on timeout/cancel.
        """
        self.clear_finger_status()
        deadline = time.monotonic() + timeout_s if timeout_s > 0 else float("inf")
        while time.monotonic() < deadline:
            if cancel_check and cancel_check():
                return None
            if self.query_finger_ready():
                return self.read_raw_image()
            time.sleep(poll_interval_s)
        return None
