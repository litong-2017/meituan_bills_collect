"""设备连接与美团 app 拉起。

通过 adb 有线连接的设备使用 uiautomator2 建立 UI 自动化会话。
"""

from __future__ import annotations

import subprocess
import time
from typing import Optional

import uiautomator2 as u2

# 美团主站包名（外卖为 com.sankuai.meituan.takeoutnew，可按需替换）
DEFAULT_PACKAGE = "com.sankuai.meituan"


class DeviceError(RuntimeError):
    """设备连接相关错误。"""


def list_adb_devices() -> list[str]:
    """返回处于 device 状态的 adb 序列号列表。"""
    try:
        out = subprocess.run(
            ["adb", "devices"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except FileNotFoundError as exc:  # 未安装 adb
        raise DeviceError("找不到 adb，请确认已安装 Android Platform Tools 并加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError("adb devices 超时，请检查数据线/驱动") from exc

    serials: list[str] = []
    for line in out.stdout.splitlines()[1:]:
        line = line.strip()
        if not line or "\t" not in line:
            continue
        serial, state = line.split("\t", 1)
        if state.strip() == "device":
            serials.append(serial.strip())
    return serials


def connect(serial: Optional[str] = None) -> u2.Device:
    """连接 USB 设备并返回 uiautomator2 Device。

    serial 为空时自动选择唯一在线设备；存在多台时要求显式指定。
    """
    serials = list_adb_devices()
    if not serials:
        raise DeviceError(
            "没有检测到已授权的 adb 设备。请用数据线连接手机，开启『USB 调试』，"
            "并在手机上确认授权（adb devices 应显示 device）。"
        )
    if serial is None:
        if len(serials) > 1:
            raise DeviceError(
                f"检测到多台设备 {serials}，请用 --serial 指定其中一台。"
            )
        serial = serials[0]
    elif serial not in serials:
        raise DeviceError(f"指定的设备 {serial} 不在线，当前在线：{serials}")

    try:
        d = u2.connect(serial)
        # 触发一次连接，确认 atx-agent / uiautomator 已就绪
        _ = d.info
    except Exception as exc:  # noqa: BLE001 - 透出底层连接错误
        raise DeviceError(
            f"连接设备 {serial} 失败：{exc}\n"
            "首次使用请确保 uiautomator2 已在手机上初始化（uiautomator2 会自动推送 atx-agent）。"
        ) from exc
    return d


def launch_app(d: u2.Device, package: str = DEFAULT_PACKAGE, wait: float = 3.0) -> None:
    """尝试拉起指定 app（默认美团）。

    注意：仅负责把 app 切到前台，是否停在订单列表页仍需人工到位。
    """
    d.app_start(package, use_monkey=True)
    time.sleep(wait)


def screen_size(d: u2.Device) -> tuple[int, int]:
    """返回当前窗口尺寸 (width, height)，已按横竖屏旋转修正。"""
    w, h = d.window_size()
    return int(w), int(h)
