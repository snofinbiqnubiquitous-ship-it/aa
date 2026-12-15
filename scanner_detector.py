"""
Windows Raw Input API (user32.dll) を用いたバーコードスキャナー接続検知モジュール。
WMI・PowerShell・管理者権限を使わず、数ミリ秒でUSB/HIDキーボード型スキャナーの接続状態を判定する。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import time
from dataclasses import dataclass
from typing import Iterable

RIM_TYPEKEYBOARD = 1
RIDI_DEVICENAME = 0x20000007

# 主要バーコードスキャナーメーカーのUSBベンダーID (16進4桁大文字)
KNOWN_SCANNER_VENDORS: dict[str, str] = {
    "0C2E": "Honeywell / Metrologic",
    "05E0": "Zebra / Symbol",
    "05F9": "Datalogic / PSC",
    "065A": "Opticon",
    "0745": "Keyence",
    "04B4": "CipherLab / Cypress",
    "1504": "Bixolon / Marson",
    "1A86": "Generic Serial/HID Scanner",
    "2DD6": "Newland",
    "0536": "Hand Held Products (Honeywell)",
}

_VID_PID_PATTERN = re.compile(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})")


@dataclass(frozen=True)
class DetectedDevice:
    """検知されたHIDキーボードデバイス情報。"""

    device_path: str
    vid: str
    pid: str
    vendor_name: str


class _RAWINPUTDEVICELIST(ctypes.Structure):
    _fields_ = [
        ("hDevice", ctypes.c_void_p),
        ("dwType", wt.DWORD),
    ]


def parse_vid_pid(device_path: str) -> tuple[str, str] | None:
    """デバイスパスから (VID, PID) を大文字4桁で抽出する。"""
    match = _VID_PID_PATTERN.search(device_path)
    if not match:
        return None
    return match.group(1).upper(), match.group(2).upper()


def enumerate_keyboard_device_paths() -> list[str]:
    """現在接続中のHIDキーボード系RawInputデバイスパス一覧を返す。"""
    user32 = ctypes.windll.user32
    user32.GetRawInputDeviceList.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wt.UINT),
        wt.UINT,
    ]
    user32.GetRawInputDeviceList.restype = wt.UINT
    user32.GetRawInputDeviceInfoW.argtypes = [
        ctypes.c_void_p,
        wt.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(wt.UINT),
    ]
    user32.GetRawInputDeviceInfoW.restype = wt.UINT

    count = wt.UINT(0)
    struct_size = ctypes.sizeof(_RAWINPUTDEVICELIST)
    res = user32.GetRawInputDeviceList(None, ctypes.byref(count), struct_size)
    if res == 0xFFFFFFFF or count.value == 0:
        return []

    devices = (_RAWINPUTDEVICELIST * count.value)()
    res = user32.GetRawInputDeviceList(devices, ctypes.byref(count), struct_size)
    if res == 0xFFFFFFFF:
        return []

    paths: list[str] = []
    for dev in devices[:res]:
        if dev.dwType != RIM_TYPEKEYBOARD:
            continue
        char_len = wt.UINT(0)
        info_res = user32.GetRawInputDeviceInfoW(
            dev.hDevice, RIDI_DEVICENAME, None, ctypes.byref(char_len)
        )
        if info_res == 0xFFFFFFFF or char_len.value == 0:
            continue
        buf = ctypes.create_unicode_buffer(char_len.value + 1)
        info_res = user32.GetRawInputDeviceInfoW(
            dev.hDevice, RIDI_DEVICENAME, buf, ctypes.byref(char_len)
        )
        if info_res != 0xFFFFFFFF and buf.value:
            paths.append(buf.value)

    return paths


def find_connected_scanners(
    target_vid: str = "",
    target_pid: str = "",
    device_paths: Iterable[str] | None = None,
) -> list[DetectedDevice]:
    """
    接続中のバーコードスキャナーを検出して返す。
    target_vid / target_pid が指定されている場合はそれに一致するデバイスを優先判定し、
    未指定時は KNOWN_SCANNER_VENDORS に含まれるVIDを自動検知する。
    """
    paths = list(device_paths) if device_paths is not None else enumerate_keyboard_device_paths()
    norm_vid = target_vid.strip().upper()
    norm_pid = target_pid.strip().upper()

    found: list[DetectedDevice] = []
    seen_keys: set[tuple[str, str]] = set()

    for path in paths:
        parsed = parse_vid_pid(path)
        if not parsed:
            continue
        vid, pid = parsed

        matched = False
        if norm_vid:
            if vid == norm_vid and (not norm_pid or pid == norm_pid):
                matched = True
        elif vid in KNOWN_SCANNER_VENDORS:
            matched = True

        if matched and (vid, pid) not in seen_keys:
            seen_keys.add((vid, pid))
            vendor = KNOWN_SCANNER_VENDORS.get(vid, f"USB Scanner (VID_{vid})")
            found.append(
                DetectedDevice(
                    device_path=path,
                    vid=vid,
                    pid=pid,
                    vendor_name=vendor,
                )
            )

    return found


class ScanInputClassifier:
    """
    バーコードスキャナー入力とキーボード手入力を打鍵間隔で自動判別するクラス。
    - スキャナー: 4文字以上を平均45ms以下・最大90ms以下で連続入力し、編集キーを使わない
    - 手入力: 打鍵間隔が広い、またはBackSpace/Delete等の編集キーを含む
    """

    MIN_SCANNER_CHARS = 4
    MAX_AVG_INTERVAL_MS = 45.0
    MAX_SINGLE_INTERVAL_MS = 90.0

    def __init__(self) -> None:
        self._last_ts: float | None = None
        self._intervals_ms: list[float] = []
        self._has_manual_edit: bool = False

    def reset(self) -> None:
        self._last_ts = None
        self._intervals_ms.clear()
        self._has_manual_edit = False

    def mark_manual_edit(self) -> None:
        """BackSpace / Delete / 貼付け等の手動編集を検出したときに呼ぶ。"""
        self._has_manual_edit = True

    def record_char(self, now: float | None = None) -> None:
        """印字可能文字が1文字入力された時刻を記録する。"""
        ts = time.perf_counter() if now is None else now
        if self._last_ts is not None:
            dt_ms = (ts - self._last_ts) * 1000.0
            self._intervals_ms.append(dt_ms)
        self._last_ts = ts

    def is_scanner_input(self, current_text: str) -> bool:
        """現在の入力シーケンスがバーコードスキャナーによる高速入力かを判定する。"""
        text = current_text.strip()
        if self._has_manual_edit:
            return False
        if len(text) < self.MIN_SCANNER_CHARS:
            return False
        if len(self._intervals_ms) < self.MIN_SCANNER_CHARS - 1:
            return False

        avg_ms = sum(self._intervals_ms) / len(self._intervals_ms)
        max_ms = max(self._intervals_ms)
        return avg_ms <= self.MAX_AVG_INTERVAL_MS and max_ms <= self.MAX_SINGLE_INTERVAL_MS
