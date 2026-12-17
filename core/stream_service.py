"""
Dịch vụ điều phối luồng phát màn hình AIO + Overlay cảm biến + Live Preview (core/stream_service.py).

Dùng cho Web UI (`web_app.py`) và có thể nhúng vào bất kỳ giao diện điều khiển nào:
  - Quản lý `SensorHub` chạy nền liên tục.
  - Đổi cấu hình HUD (`overlay`) và độ sáng (`brightness`) tức thời (real-time) mà không cần
    ngắt USB hay mở lại file video.
  - Giữ khung hình xem trước JPEG 1:1 với màn hình thật (cả khi đang stream lẫn khi tạm dừng).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Mapping, Optional

import cv2
import numpy as np

from drivers import available_drivers, get_driver

from .autostart import is_autostart_enabled, set_autostart
from .media_engine import DARK_GRID, IMAGE_EXTENSIONS, TEST_PATTERN, FramePacer, FrameScaler, MediaEngine
from .overlay import DEFAULT_OVERLAY, PRESETS, OverlayRenderer
from .sensors import SensorHub
from .usb_transport import TransportError

log = logging.getLogger("aio.service")

VIDEO_EXTENSIONS = frozenset({".mp4", ".gif", ".webm", ".avi", ".mov", ".mkv", ".m4v"})
ALLOWED_MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
VIRTUAL_SOURCES = (TEST_PATTERN, DARK_GRID)

DEFAULT_APP_CONFIG: Dict[str, Any] = {
    "device": "valkyrie_b360gt",
    "simulate": False,
    "preview": False,
    "log_level": "INFO",
    "stats_interval": 5,
    "media": {
        "source": TEST_PATTERN,
        "scale_mode": "crop",
        "rotate": 0,
        "loop": True,
        "fps": 30,
        "static_fps": 2,
        "cache_mb": 256,
        "prefetch": 3,
        "hw_decode": False,
    },
    "driver_options": {
        "vid": "0x374A",
        "pid": "0xA005",
        "width": 480,
        "height": 480,
        "brightness": 80,
        "interface": 0,
        "endpoint_out": None,
        "endpoint_in": None,
        "timeout_ms": 1000,
    },
    "overlay": dict(DEFAULT_OVERLAY),
    "reconnect": {
        "enabled": True,
        "delay_sec": 2.0,
        "max_attempts": 0,
    },
}


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def is_virtual_source(source: Optional[str]) -> bool:
    if not source:
        return True
    s = str(source).strip().lower()
    return s in VIRTUAL_SOURCES or s.startswith("solid:")


def sanitize_filename(filename: str) -> str:
    """Chuyển tên file tải lên về ASCII an toàn (OpenCV VideoCapture Windows kỵ đường dẫn có dấu)."""
    base, ext = os.path.splitext(os.path.basename(filename))
    ext = ext.lower()
    norm = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^A-Za-z0-9._-]+", "_", norm).strip("._-")
    if not norm:
        norm = f"media_{int(time.time())}"
    return f"{norm}{ext}"


def probe_usb_presence(vid: int = 0x374A, pid: int = 0xA005) -> bool:
    """Kiểm tra nhanh thiết bị USB có đang cắm trên máy không (không mở handle WinUSB)."""
    try:
        import usb.core
        from .usb_transport import _libusb_backend

        dev = usb.core.find(idVendor=vid, idProduct=pid, backend=_libusb_backend())
        return dev is not None
    except Exception:
        return False


_ROTATE_CV2 = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


def rotate_output_frame(frame: np.ndarray, deg: int) -> np.ndarray:
    code = _ROTATE_CV2.get(int(deg) % 360)
    if code is None:
        return frame
    rotated = cv2.rotate(frame, code)
    # Nếu màn không vuông mà xoay 90/270 thì đưa lại về đúng kích thước buffer của driver.
    if rotated.shape[:2] != frame.shape[:2]:
        rotated = cv2.resize(rotated, (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_LINEAR)
    return np.ascontiguousarray(rotated)


class StreamService:
    def __init__(self, config_path: str, assets_dir: Optional[str] = None) -> None:
        self.config_path = os.path.abspath(config_path)
        self.root_dir = os.path.dirname(self.config_path)
        self.assets_dir = os.path.abspath(assets_dir or os.path.join(self.root_dir, "assets"))
        os.makedirs(self.assets_dir, exist_ok=True)

        self._cfg_lock = threading.RLock()
        self.config: Dict[str, Any] = self._load_disk_config()

        w = int(self.config["driver_options"].get("width") or 480)
        h = int(self.config["driver_options"].get("height") or 480)
        self.sensors = SensorHub(interval_sec=1.0)
        self.overlay = OverlayRenderer(w, h, self.config.get("overlay"))

        self._worker: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._reload_media_evt = threading.Event()
        self._driver = None
        self._state_lock = threading.Lock()

        self._is_running = False
        self._actual_fps = 0.0
        self._frames_sent = 0
        self._bytes_sent = 0
        self._is_cached = False
        self._last_error: Optional[str] = None
        self._device_info: Dict[str, Any] = {}

        self._preview_lock = threading.Lock()
        self._preview_jpeg: Optional[bytes] = None
        self._preview_ts: float = 0.0
        self._idle_bg_cache: Dict[str, np.ndarray] = {}

    # -------------------------------------------------------------- config --
    def _load_disk_config(self) -> Dict[str, Any]:
        user: Dict[str, Any] = {}
        if os.path.isfile(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8-sig") as f:
                    user = json.load(f)
            except Exception as exc:
                log.warning("Không đọc được %s (%s) → dùng cấu hình mặc định.", self.config_path, exc)
        return deep_merge(DEFAULT_APP_CONFIG, user)

    def save_config(self) -> None:
        with self._cfg_lock:
            payload = json.dumps(self.config, indent=2, ensure_ascii=False)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload + "\n")
        os.replace(tmp, self.config_path)

    def get_config(self) -> Dict[str, Any]:
        with self._cfg_lock:
            return json.loads(json.dumps(self.config))

    def resolve_media_source(self, source: Optional[str]) -> str:
        if not source:
            return TEST_PATTERN
        s = str(source).strip()
        if is_virtual_source(s):
            return s
        p = os.path.expanduser(s)
        if not os.path.isabs(p):
            p = os.path.join(self.root_dir, p)
        if os.path.isfile(p):
            return p
        # Thử tìm trong assets/
        alt = os.path.join(self.assets_dir, os.path.basename(s))
        if os.path.isfile(alt):
            return alt
        log.warning("Không tìm thấy media '%s' → dùng '%s'.", s, DARK_GRID)
        return DARK_GRID

    # ----------------------------------------------------------- lifecycle --
    def startup(self, auto_start_stream: bool = True) -> None:
        self.sensors.start()
        if auto_start_stream:
            try:
                self.start_stream()
            except Exception as exc:
                log.warning("Tự động kết nối màn hình lúc khởi động chưa thành công: %s", exc)

    def shutdown(self) -> None:
        self.stop_stream()
        self.sensors.stop()

    # -------------------------------------------------------------- stream --
    def start_stream(self, simulate: Optional[bool] = None) -> Dict[str, Any]:
        with self._cfg_lock:
            if simulate is not None:
                self.config["simulate"] = bool(simulate)
        if self._worker is not None and self._worker.is_alive():
            if simulate is not None:
                self.stop_stream()
            else:
                return self.get_status()

        self._stop_evt.clear()
        self._reload_media_evt.clear()
        with self._state_lock:
            self._last_error = None
        self._worker = threading.Thread(target=self._stream_loop, name="aio-streamer", daemon=True)
        self._worker.start()
        # Chờ tối đa 0.6s để bắt lỗi mở USB ngay nếu có (vd MythCool đang mở)
        for _ in range(12):
            time.sleep(0.05)
            st = self.get_status()
            if st["is_streaming"] or st["last_error"]:
                break
        return self.get_status()

    def stop_stream(self) -> Dict[str, Any]:
        self._stop_evt.set()
        self._reload_media_evt.set()
        w = self._worker
        if w is not None and w.is_alive():
            w.join(timeout=3.0)
        self._worker = None
        with self._state_lock:
            self._is_running = False
            self._actual_fps = 0.0
        return self.get_status()

    def _encode_preview(self, frame_bgr: np.ndarray) -> None:
        now = time.monotonic()
        if now - self._preview_ts < 0.075:  # giới hạn encode JPEG ~13 fps cho Web preview
            return
        ok, buf = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok:
            with self._preview_lock:
                self._preview_jpeg = buf.tobytes()
                self._preview_ts = now

    def _stream_loop(self) -> None:
        cfg = self.get_config()
        simulate = bool(cfg.get("simulate", False))
        dev_name = cfg.get("device", "valkyrie_b360gt")
        drv_opts = cfg.get("driver_options", {})
        reconnect = cfg.get("reconnect", {})

        driver = get_driver(dev_name, drv_opts, simulate=simulate)
        delay_sec = max(0.5, float(reconnect.get("delay_sec", 2.0)))
        max_attempts = int(reconnect.get("max_attempts") or 0)
        attempt = 0
        while not self._stop_evt.is_set():
            try:
                driver.connect()
                break
            except Exception as exc:
                attempt += 1
                msg = str(exc)
                with self._state_lock:
                    self._is_running = False
                    self._last_error = msg
                if not reconnect.get("enabled", True) or (max_attempts and attempt >= max_attempts):
                    log.error("Không mở được thiết bị '%s': %s", dev_name, msg)
                    return
                log.warning("Chờ thiết bị '%s' (%d): %s — thử lại sau %.1fs", dev_name, attempt, msg, delay_sec)
                if self._stop_evt.wait(delay_sec):
                    return
        if self._stop_evt.is_set():
            driver.disconnect()
            return

        self._driver = driver
        if self.overlay.width != driver.width or self.overlay.height != driver.height:
            self.overlay = OverlayRenderer(driver.width, driver.height, self.config.get("overlay"))

        with self._state_lock:
            self._is_running = True
            self._last_error = None
            self._device_info = driver.get_info()

        try:
            while not self._stop_evt.is_set():
                self._reload_media_evt.clear()
                cur_cfg = self.get_config()
                mcfg = cur_cfg["media"]
                source = self.resolve_media_source(mcfg.get("source"))
                wanted_fps = float(mcfg.get("fps") or driver.fps)
                # Khi bật đồng hồ/cảm biến trên ảnh tĩnh, giữ tối thiểu 2 FPS để đồng hồ cập nhật mượt.
                overlay_on = bool(cur_cfg.get("overlay", {}).get("enabled", True))
                static_fps = float(mcfg.get("static_fps") or 2.0)
                if overlay_on and static_fps < 2.0:
                    static_fps = 2.0

                rotate_deg = int(mcfg.get("rotate") or 0) % 360

                try:
                    engine = MediaEngine(
                        source,
                        driver.width,
                        driver.height,
                        fps=wanted_fps,
                        static_fps=static_fps,
                        scale_mode=mcfg.get("scale_mode", "crop"),
                        rotate=0,  # xoay cả khung + HUD ở bước cuối để chữ HUD cũng xoay theo chiều lắp bơm
                        loop=bool(mcfg.get("loop", True)),
                        encoder=None,  # cache khung BGR đã scale, ghép HUD động ở luồng gửi
                        prefetch=int(mcfg.get("prefetch") or 3),
                        cache_mb=float(mcfg.get("cache_mb", 256)),
                        hw_decode=bool(mcfg.get("hw_decode", False)),
                    )
                except Exception as exc:
                    log.error("Lỗi mở nguồn media '%s': %s", source, exc)
                    with self._state_lock:
                        self._last_error = str(exc)
                    time.sleep(0.5)
                    continue

                pacer = FramePacer(engine.fps)
                t_stat = time.perf_counter()
                n_stat = 0
                usb_errors = 0

                try:
                    for base_frame in engine.stream():
                        if self._stop_evt.is_set() or self._reload_media_evt.is_set():
                            break

                        snap = self.sensors.latest()
                        composed = self.overlay.apply(base_frame, snap)
                        self._encode_preview(composed)
                        hw_frame = rotate_output_frame(composed, rotate_deg) if rotate_deg else composed
                        payload = driver.encode(hw_frame)

                        pacer.wait()
                        if self._stop_evt.is_set() or self._reload_media_evt.is_set():
                            break

                        try:
                            driver.send(payload)
                            usb_errors = 0
                        except TransportError as exc:
                            usb_errors += 1
                            log.warning("Lỗi gửi USB (%d): %s", usb_errors, exc)
                            with self._state_lock:
                                self._last_error = str(exc)
                            if usb_errors >= 3 and reconnect.get("enabled", True):
                                driver.disconnect()
                                time.sleep(max(0.5, float(reconnect.get("delay_sec", 2.0))))
                                driver.connect()
                                usb_errors = 0
                                with self._state_lock:
                                    self._last_error = None
                                    self._device_info = driver.get_info()

                        n_stat += 1
                        now = time.perf_counter()
                        if now - t_stat >= 1.0:
                            with self._state_lock:
                                self._actual_fps = round(n_stat / (now - t_stat), 1)
                                self._frames_sent = driver.frames_sent
                                self._bytes_sent = driver.bytes_sent
                                self._is_cached = engine.is_cached
                                self._device_info = driver.get_info()
                            t_stat, n_stat = now, 0
                finally:
                    engine.close()

                if not mcfg.get("loop", True) and not self._reload_media_evt.is_set():
                    break
        except Exception as exc:
            log.exception("Luồng stream dừng do lỗi: %s", exc)
            with self._state_lock:
                self._last_error = str(exc)
        finally:
            driver.disconnect()
            self._driver = None
            with self._state_lock:
                self._is_running = False
                self._actual_fps = 0.0

    # ------------------------------------------------------- live updates --
    def update_overlay(self, patch: Mapping[str, Any], save: bool = True) -> Dict[str, Any]:
        with self._cfg_lock:
            self.overlay.update_config(patch)
            self.config["overlay"] = dict(self.overlay.config)
        if save:
            self.save_config()
        return dict(self.overlay.config)

    def update_media(self, patch: Mapping[str, Any], save: bool = True) -> Dict[str, Any]:
        need_reload = False
        with self._cfg_lock:
            m = self.config["media"]
            for k in ("source", "scale_mode", "rotate", "loop", "fps", "static_fps", "cache_mb", "hw_decode"):
                if k in patch and patch[k] is not None and m.get(k) != patch[k]:
                    m[k] = patch[k]
                    need_reload = True
        self._idle_bg_cache.clear()
        if save:
            self.save_config()
        if need_reload and self._is_running:
            self._reload_media_evt.set()
        return dict(self.config["media"])

    def set_brightness(self, brightness: int, save: bool = True) -> int:
        val = max(0, min(100, int(brightness)))
        with self._cfg_lock:
            self.config["driver_options"]["brightness"] = val
        drv = self._driver
        if drv is not None and hasattr(drv, "set_brightness"):
            try:
                drv.set_brightness(val)
            except TransportError as exc:
                log.warning("Không đặt được độ sáng: %s", exc)
        if save:
            self.save_config()
        return val

    def update_device(self, device: Optional[str] = None, simulate: Optional[bool] = None,
                      driver_options: Optional[Mapping[str, Any]] = None, save: bool = True) -> Dict[str, Any]:
        was_running = self._is_running
        if was_running:
            self.stop_stream()
        with self._cfg_lock:
            if device:
                self.config["device"] = str(device)
            if simulate is not None:
                self.config["simulate"] = bool(simulate)
            if driver_options:
                self.config["driver_options"] = deep_merge(self.config["driver_options"], driver_options)
        if save:
            self.save_config()
        if was_running:
            self.start_stream()
        return self.get_status()

    # ------------------------------------------------------------ preview --
    def _build_idle_frame(self) -> np.ndarray:
        """Tạo khung nền tĩnh khi chưa chạy stream để người dùng vẫn chỉnh & xem trước HUD live."""
        cfg = self.get_config()
        w = int(cfg["driver_options"].get("width") or 480)
        h = int(cfg["driver_options"].get("height") or 480)
        mcfg = cfg["media"]
        src = self.resolve_media_source(mcfg.get("source"))
        key = f"{src}|{w}x{h}|{mcfg.get('scale_mode')}|{mcfg.get('rotate')}"
        bg = self._idle_bg_cache.get(key)
        if bg is None:
            try:
                eng = MediaEngine(
                    src, w, h, fps=10, static_fps=1,
                    scale_mode=mcfg.get("scale_mode", "crop"),
                    rotate=int(mcfg.get("rotate") or 0),
                    loop=False, encoder=None, cache_mb=0,
                )
                try:
                    for frame in eng.stream():
                        bg = frame
                        break
                finally:
                    eng.close()
            except Exception:
                bg = None
            if bg is None:
                bg = np.zeros((h, w, 3), dtype=np.uint8)
            self._idle_bg_cache.clear()
            self._idle_bg_cache[key] = bg
        return self.overlay.apply(bg, self.sensors.latest())

    def get_preview_jpeg(self) -> bytes:
        if self._is_running:
            with self._preview_lock:
                if self._preview_jpeg is not None:
                    return self._preview_jpeg
        frame = self._build_idle_frame()
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        return buf.tobytes() if ok else b""

    # ------------------------------------------------------ media library --
    def list_media(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = [
            {"id": DARK_GRID, "name": "Nền tối Cyber Grid (động)", "kind": "builtin", "size_kb": 0},
            {"id": TEST_PATTERN, "name": "Hình Test Pattern (động)", "kind": "builtin", "size_kb": 0},
            {"id": "solid:#080C16", "name": "Nền Đen Midnight (#080C16)", "kind": "builtin", "size_kb": 0},
        ]
        if os.path.isdir(self.assets_dir):
            for fname in sorted(os.listdir(self.assets_dir)):
                ext = os.path.splitext(fname)[1].lower()
                if ext not in ALLOWED_MEDIA_EXTENSIONS:
                    continue
                full = os.path.join(self.assets_dir, fname)
                if not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, self.root_dir).replace("\\", "/")
                kind = "image" if ext in IMAGE_EXTENSIONS else ("gif" if ext == ".gif" else "video")
                items.append({
                    "id": rel,
                    "name": fname,
                    "kind": kind,
                    "size_kb": round(os.path.getsize(full) / 1024.0, 1),
                })
        return items

    def save_uploaded_media(self, filename: str, content: bytes) -> Dict[str, Any]:
        ext = os.path.splitext(filename)[1].lower()
        if ext not in ALLOWED_MEDIA_EXTENSIONS:
            raise ValueError(f"Định dạng '{ext}' không hỗ trợ. Chọn ảnh/GIF/video ({', '.join(sorted(ALLOWED_MEDIA_EXTENSIONS))})")
        safe = sanitize_filename(filename)
        dest = os.path.join(self.assets_dir, safe)
        if os.path.exists(dest):
            stem, ext2 = os.path.splitext(safe)
            dest = os.path.join(self.assets_dir, f"{stem}_{int(time.time()) % 10000}{ext2}")
        with open(dest, "wb") as f:
            f.write(content)
        rel = os.path.relpath(dest, self.root_dir).replace("\\", "/")
        return {"id": rel, "name": os.path.basename(dest), "size_kb": round(len(content) / 1024.0, 1)}

    def delete_media(self, media_id: str) -> bool:
        if is_virtual_source(media_id):
            return False
        target = os.path.abspath(os.path.join(self.root_dir, media_id))
        if not target.startswith(self.assets_dir + os.sep) or not os.path.isfile(target):
            return False
        os.remove(target)
        with self._cfg_lock:
            if self.config["media"].get("source") == media_id:
                self.config["media"]["source"] = DARK_GRID
                if self._is_running:
                    self._reload_media_evt.set()
        self.save_config()
        return True

    def set_autostart(self, enabled: bool, port: int = 8765) -> bool:
        return set_autostart(bool(enabled), self.root_dir, port=port)

    # ------------------------------------------------------------- status --
    def get_status(self) -> Dict[str, Any]:
        cfg = self.get_config()
        with self._state_lock:
            running = self._is_running
            fps = self._actual_fps
            frames = self._frames_sent
            nbytes = self._bytes_sent
            cached = self._is_cached
            err = self._last_error
            dev_info = dict(self._device_info)

        b360_usb_online = True if (running and not cfg.get("simulate")) else probe_usb_presence(0x374A, 0xA005)
        drivers_list = []
        for did, cls in sorted(available_drivers().items()):
            drivers_list.append({
                "id": did,
                "name": cls.DISPLAY_NAME,
                "resolution": f"{cls.DEFAULT_WIDTH}x{cls.DEFAULT_HEIGHT}",
                "color_format": cls.COLOR_FORMAT,
                "verified": cls.VERIFIED,
            })

        return {
            "is_streaming": running,
            "simulate": bool(cfg.get("simulate")),
            "autostart": is_autostart_enabled(),
            "device": cfg.get("device"),
            "b360gt_usb_detected": b360_usb_online,
            "actual_fps": fps,
            "frames_sent": frames,
            "mb_sent": round(nbytes / 1048576.0, 1),
            "is_cached": cached,
            "last_error": err,
            "device_info": dev_info,
            "brightness": int(cfg.get("driver_options", {}).get("brightness") or 80),
            "presets": list(PRESETS),
            "drivers": drivers_list,
            "sensors": self.sensors.latest().to_dict(),
            "config": cfg,
        }
