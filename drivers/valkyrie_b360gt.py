"""
Driver Valkyrie B360-GT — màn LCD 480x480 của tản AIO Valkyrie (USB 374A:A005, tên USB "Vk-Copl-08").

Giao thức "BoWei" (dịch ngược từ MSDisplayAddon.node của Myth.Cool, đã kiểm chứng trên máy thật):

    Interface 0 (vendor 0xFF), Bulk OUT 0x02, Bulk IN 0x81, driver WinUSB có sẵn (không cần Zadig).

    Gói lệnh (host → thiết bị):    cmd:u16 LE | len:u32 LE | payload[len]
    Phản hồi (thiết bị → host):    (cmd|0x8000):u16 | len:u32 | payload[len]
    Nếu tổng độ dài là bội số của 4096 thì gửi thêm 1 gói rỗng (ZLP), giống phần mềm gốc.

    0x1003  bắt tay: payload u32 0x00012345 → trạng thái u32 (0 = OK)
    0x0001  thông tin màn: pixel_fmt, bpp, stride, width, height, ?, smem_len (7 x u32)
    0x0004  firmware: sw_ver u32, hw_ver u16, serial 26 byte ASCII
    0x0002  độ sáng: payload 1 byte (Myth.Cool gửi 0x50 = 80)
    0x1001  bắt đầu khung: payload u32 = số byte điểm ảnh → trạng thái u32 (0 = OK),
            sau đó gửi điểm ảnh thô RGB565 little-endian theo khối 128 KB.

Màn giữ khung cuối khi ngừng gửi, nên khi thoát không cần lệnh tắt.
"""

from __future__ import annotations

import struct
import threading
from typing import Any, Dict, Optional

from core.usb_transport import TransportError, UsbBulkDevice, parse_int

from .base_driver import BaseDriver

CMD_DEVICE_INFO = 0x0001
CMD_BRIGHTNESS = 0x0002
CMD_FIRMWARE = 0x0004
CMD_FRAME = 0x1001
CMD_HANDSHAKE = 0x1003

HANDSHAKE_MAGIC = 0x12345
FRAME_CHUNK = 0x20000   # 128 KB / lần ghi, giống Myth.Cool
ZLP_ALIGN = 0x1000

_HEADER = struct.Struct("<HI")


class ValkyrieB360GTDriver(BaseDriver):
    DRIVER_ID = "valkyrie_b360gt"
    ALIASES = ("b360gt", "b360_gt", "valkyrie_b360", "vk_copl")
    DISPLAY_NAME = "Valkyrie B360-GT LCD"
    DEFAULT_WIDTH = 480
    DEFAULT_HEIGHT = 480
    DEFAULT_FPS = 30
    COLOR_FORMAT = "rgb565"
    VERIFIED = True

    DEFAULT_VID = 0x374A
    DEFAULT_PID = 0xA005

    def __init__(self, options=None, *, simulate: bool = False):
        super().__init__(options, simulate=simulate)
        opts = self.options
        self.brightness: Optional[int] = None
        if opts.get("brightness") is not None:
            self.brightness = max(0, min(100, parse_int(opts.get("brightness"))))
        self.device_info: Dict[str, Any] = {}
        self._lock = threading.Lock()  # lệnh điều khiển (độ sáng) có thể gọi từ luồng khác
        self._usb = UsbBulkDevice(
            parse_int(opts.get("vid"), self.DEFAULT_VID),
            parse_int(opts.get("pid"), self.DEFAULT_PID),
            interface=parse_int(opts.get("interface"), 0),
            endpoint_out=parse_int(opts.get("endpoint_out"), None),
            endpoint_in=parse_int(opts.get("endpoint_in"), None),
            timeout_ms=parse_int(opts.get("timeout_ms"), 1000),
        )

    # ------------------------------------------------------------ giao thức --
    def _send_packet(self, data) -> None:
        self._usb.write(data)
        if len(data) % ZLP_ALIGN == 0:
            self._usb.write_zlp()

    def _command(self, cmd: int, payload: bytes = b"") -> bytes:
        """Gửi lệnh, chờ phản hồi đúng mã (cmd|0x8000) và trả về payload phản hồi."""
        self._send_packet(_HEADER.pack(cmd, len(payload)) + payload)
        want = cmd | 0x8000
        for _ in range(4):  # bỏ qua phản hồi cũ còn sót trong hàng đợi IN
            resp = self._usb.read(4096)
            if len(resp) < _HEADER.size:
                continue
            code, length = _HEADER.unpack_from(resp)
            if code == want:
                return resp[_HEADER.size:_HEADER.size + length]
            self.log.debug("Bỏ phản hồi lạ %04X (đang chờ %04X)", code, want)
        raise TransportError(f"Thiết bị không phản hồi lệnh {cmd:#06x}")

    def _status_command(self, cmd: int, payload: bytes = b"") -> None:
        resp = self._command(cmd, payload)
        status = struct.unpack_from("<I", resp)[0] if len(resp) >= 4 else 0
        if status:
            raise TransportError(f"Lệnh {cmd:#06x} bị từ chối (mã {status})")

    def _read_device_info(self) -> None:
        info: Dict[str, Any] = {}
        try:
            r = self._command(CMD_DEVICE_INFO)
            if len(r) >= 28:
                fmt, bpp, stride, w, h, _, smem = struct.unpack_from("<7I", r)
                info.update(pixel_format=fmt, bpp=bpp, stride=stride, panel_width=w,
                            panel_height=h, smem_len=smem)
        except TransportError as exc:
            self.log.debug("Không đọc được thông tin màn: %s", exc)
        try:
            r = self._command(CMD_FIRMWARE)
            if len(r) >= 6:
                sw, hw = struct.unpack_from("<IH", r)
                info.update(sw_version=sw, hw_version=hw,
                            serial=r[6:32].split(b"\x00")[0].decode("ascii", "replace"))
        except TransportError as exc:
            self.log.debug("Không đọc được firmware: %s", exc)
        self.device_info = info

        pw, ph = info.get("panel_width"), info.get("panel_height")
        if pw and ph and (pw, ph) != (self.width, self.height):
            self.log.warning("Màn báo độ phân giải %dx%d nhưng cấu hình là %dx%d.", pw, ph, self.width, self.height)
        if info.get("bpp") not in (None, 16):
            self.log.warning("Màn báo %s bit/điểm ảnh — driver chỉ gửi RGB565 (16 bit).", info.get("bpp"))

    # ------------------------------------------------------------ BaseDriver --
    def _open(self) -> None:
        usb = self._usb
        self.log.info("Đang mở USB %04X:%04X ...", usb.vid, usb.pid)
        usb.open()
        try:
            usb.drain()
            self._status_command(CMD_HANDSHAKE, struct.pack("<I", HANDSHAKE_MAGIC))
            self._read_device_info()
            if self.brightness is not None:
                self._status_command(CMD_BRIGHTNESS, bytes([self.brightness]))
        except TransportError:
            usb.close()
            raise
        info = self.device_info
        self.log.info("Màn %sx%s | SN %s | fw %s/hw %s", info.get("panel_width", "?"), info.get("panel_height", "?"),
                      info.get("serial", "?"), info.get("sw_version", "?"), info.get("hw_version", "?"))

    def _write(self, payload: bytes) -> None:
        size = len(payload)
        with self._lock:
            self._status_command(CMD_FRAME, struct.pack("<I", size))
            # Slice bytes (copy tầng C) — pyusb chuyển memoryview sang array từng byte rất chậm.
            for off in range(0, size, FRAME_CHUNK):
                self._send_packet(payload[off:off + FRAME_CHUNK])

    def _close(self) -> None:
        self._usb.close()

    # -------------------------------------------------------------- tiện ích --
    def set_brightness(self, value: int) -> None:
        """Đặt độ sáng 0..100 (áp dụng ngay nếu đang kết nối, lưu lại cho lần kết nối sau)."""
        value = max(0, min(100, int(value)))
        self.brightness = value
        if self.is_connected and not self.simulate:
            with self._lock:
                self._status_command(CMD_BRIGHTNESS, bytes([value]))

    def get_info(self) -> Dict[str, Any]:
        info = super().get_info()
        info.update(self.device_info)
        info["brightness"] = self.brightness
        info["usb"] = f"{self._usb.vid:04X}:{self._usb.pid:04X}"
        return info
