"""
Bộ vẽ giao diện HUD / cảm biến (OverlayRenderer) cho màn hình LCD AIO 480x480.

Tối ưu hiệu năng:
  - Lớp HUD RGBA được vẽ ở độ phân giải 2x (supersampling) bằng Pillow + font TrueType
    Windows (Bahnschrift / Segoe UI) để đường cong và chữ sắc nét trên màn IPS 480x480.
  - Lớp HUD chỉ được render lại khi dữ liệu cảm biến, giây đồng hồ hoặc cấu hình thay đổi
    (~2 lần/giây). Ở các khung video trung gian (30 FPS), chỉ thực hiện phép trộn alpha
    đã tính sẵn bằng NumPy (< 0.4 ms/khung).
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .sensors import SensorSnapshot

PRESETS = ("cyber_ring", "minimal_hud", "dual_gauge", "clean_clock")

DEFAULT_OVERLAY: Dict[str, Any] = {
    "enabled": True,
    "preset": "cyber_ring",
    "round_mask": False,
    "dim_background": 0.25,
    "accent_color": "#00E5FF",
    "secondary_color": "#FF3D71",
    "text_color": "#FFFFFF",
    "show_cpu": True,
    "show_gpu": True,
    "show_ram": True,
    "show_clock": True,
    "show_extra": True,
    "cpu_metric": "temp",   # "temp" | "load"
    "gpu_metric": "temp",   # "temp" | "load"
    "custom_title": "VALKYRIE B360-GT",
    "show_watermark": True,
    "watermark_text": "BKApex",
    "font_scale": 1.0,
    "offset_y": 0,
}

_FONT_CANDIDATES_BOLD = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\bahnschrift.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_CANDIDATES_REG = (
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\bahnschrift.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_FONT_CACHE: Dict[Tuple[bool, int], ImageFont.FreeTypeFont] = {}


def _get_font(size: int, bold: bool = False):
    size = max(8, int(size))
    key = (bold, size)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    for path in (_FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REG):
        if os.path.isfile(path):
            try:
                font = ImageFont.truetype(path, size=size)
                _FONT_CACHE[key] = font
                return font
            except Exception:
                continue
    return ImageFont.load_default()


def parse_hex_color(value: Any, default: Tuple[int, int, int] = (0, 229, 255)) -> Tuple[int, int, int]:
    """Đọc màu '#RRGGBB' → tuple (R, G, B)."""
    if not isinstance(value, str):
        return default
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return default
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return default


def _rgba(rgb: Tuple[int, int, int], alpha: int = 255) -> Tuple[int, int, int, int]:
    return (rgb[0], rgb[1], rgb[2], max(0, min(255, int(alpha))))


def _draw_centered(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[float, float],
    text: str,
    font,
    fill: Tuple[int, int, int, int],
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = xy[0] - tw / 2 - bbox[0]
    y = xy[1] - th / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill=fill)


def _fmt_temp(val: Optional[float]) -> str:
    return "--°" if val is None else f"{int(round(val))}°"


def _fmt_pct(val: Optional[float]) -> str:
    return "--%" if val is None else f"{int(round(val))}%"


def _metric_value_and_ratio(
    temp_c: Optional[float],
    load_pct: Optional[float],
    prefer: str,
) -> Tuple[str, str, float]:
    """Trả về (chữ chính, chữ phụ, tỷ lệ 0..1 cho thanh/vòng đo)."""
    if prefer == "load" or temp_c is None:
        primary = _fmt_pct(load_pct)
        secondary = f"{int(round(temp_c))}°C" if temp_c is not None else "LOAD"
        ratio = 0.0 if load_pct is None else max(0.0, min(1.0, load_pct / 100.0))
    else:
        primary = _fmt_temp(temp_c)
        secondary = _fmt_pct(load_pct) if load_pct is not None else "TEMP"
        ratio = max(0.0, min(1.0, (temp_c - 20.0) / 75.0))
    return primary, secondary, ratio


class OverlayRenderer:
    """Bộ vẽ và cache lớp HUD trên khung hình BGR."""

    def __init__(self, width: int = 480, height: int = 480, config: Optional[Mapping[str, Any]] = None) -> None:
        self.width = int(width)
        self.height = int(height)
        self.config: Dict[str, Any] = dict(DEFAULT_OVERLAY)
        if config:
            self.update_config(config)

        self._cache_key: Optional[Tuple[Any, ...]] = None
        self._hud_bgr: Optional[np.ndarray] = None
        self._hud_alpha: Optional[np.ndarray] = None  # float32 (H, W, 1) trong [0..1]
        self._inv_alpha: Optional[np.ndarray] = None
        self._round_mask: Optional[np.ndarray] = None

    def update_config(self, patch: Mapping[str, Any]) -> None:
        merged = dict(self.config)
        for k, v in patch.items():
            if k in DEFAULT_OVERLAY and v is not None:
                merged[k] = v
        preset = str(merged.get("preset", "cyber_ring")).lower()
        merged["preset"] = preset if preset in PRESETS else "cyber_ring"
        merged["dim_background"] = max(0.0, min(0.9, float(merged.get("dim_background", 0.25))))
        merged["font_scale"] = max(0.65, min(1.5, float(merged.get("font_scale", 1.0))))
        merged["offset_y"] = max(-160, min(160, int(merged.get("offset_y", 0))))
        self.config = merged
        self._cache_key = None  # buộc render lại HUD ngay khung kế tiếp

    def _ensure_round_mask(self) -> np.ndarray:
        if self._round_mask is None or self._round_mask.shape[:2] != (self.height, self.width):
            yy, xx = np.ogrid[:self.height, :self.width]
            cx, cy = self.width / 2.0, self.height / 2.0
            r = min(cx, cy) - 2.0
            dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
            # Làm mượt mép tròn 2.5px để không bị răng cưa trên màn hình vuông.
            mask = np.clip((r + 1.5 - dist) / 2.5, 0.0, 1.0).astype(np.float32)
            self._round_mask = mask[..., None]
        return self._round_mask

    def _make_key(self, snap: SensorSnapshot, now_sec: int) -> Tuple[Any, ...]:
        cfg = self.config
        return (
            self.width,
            self.height,
            bool(cfg.get("enabled", True)),
            bool(cfg.get("round_mask", False)),
            bool(cfg.get("show_watermark", True)),
            str(cfg.get("watermark_text", "BKApex")),
            cfg["preset"],
            cfg["accent_color"],
            cfg["secondary_color"],
            cfg["text_color"],
            bool(cfg["show_cpu"]),
            bool(cfg["show_gpu"]),
            bool(cfg["show_ram"]),
            bool(cfg["show_clock"]),
            bool(cfg["show_extra"]),
            cfg["cpu_metric"],
            cfg["gpu_metric"],
            cfg["custom_title"],
            round(float(cfg["font_scale"]), 2),
            int(cfg["offset_y"]),
            now_sec if cfg["show_clock"] else 0,
            None if snap.cpu_temp_c is None else round(snap.cpu_temp_c),
            round(snap.cpu_percent),
            None if snap.gpu_temp_c is None else round(snap.gpu_temp_c),
            None if snap.gpu_percent is None else round(snap.gpu_percent),
            round(snap.ram_percent),
            None if snap.gpu_power_w is None else round(snap.gpu_power_w),
            None if snap.liquid_temp_c is None else round(snap.liquid_temp_c, 1),
            snap.pump_rpm,
        )

    # -------------------------------------------------------------- presets --
    def _render_hud_rgba(self, snap: SensorSnapshot) -> Image.Image:
        # Supersampling 2x rồi hạ về (W, H) giúp vòng tròn & chữ rất mịn.
        ss = 2
        W, H = self.width * ss, self.height * ss
        S = min(W, H) / 480.0  # hệ số tỉ lệ chuẩn (480x480 * 2 → S = 2.0)
        fscale = float(self.config["font_scale"])
        dy = int(self.config["offset_y"] * S * 0.5)

        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        accent = parse_hex_color(self.config["accent_color"], (0, 229, 255))
        second = parse_hex_color(self.config["secondary_color"], (255, 61, 113))
        text_rgb = parse_hex_color(self.config["text_color"], (255, 255, 255))

        if self.config.get("enabled", True):
            preset = self.config["preset"]
            if preset == "minimal_hud":
                self._draw_minimal_hud(draw, W, H, S, fscale, dy, snap, accent, second, text_rgb)
            elif preset == "dual_gauge":
                self._draw_dual_gauge(draw, W, H, S, fscale, dy, snap, accent, second, text_rgb)
            elif preset == "clean_clock":
                self._draw_clean_clock(draw, W, H, S, fscale, dy, snap, accent, second, text_rgb)
            else:
                self._draw_cyber_ring(draw, W, H, S, fscale, dy, snap, accent, second, text_rgb)

        if self.config.get("show_watermark", True):
            wm = str(self.config.get("watermark_text") or "").strip()
            if wm:
                self._draw_watermark(draw, W, H, S, wm, accent, text_rgb)

        return canvas.resize((self.width, self.height), Image.Resampling.BILINEAR)

    def _draw_watermark(self, draw: ImageDraw.ImageDraw, W: int, H: int, S: float,
                        text: str, accent, text_rgb) -> None:
        """Watermark chữ ký góc dưới bên trái (tự lùi vào trong nếu bật cắt viền tròn)."""
        font = _get_font(int(13 * S), bold=True)
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

        inset = int(74 * S) if self.config.get("round_mask") else int(12 * S)
        pad_x, pad_y = int(9 * S), int(5 * S)
        dot_r = max(2, int(3 * S))
        pill_w = tw + pad_x * 2 + dot_r * 2 + int(6 * S)
        pill_h = th + pad_y * 2

        x0 = inset
        y1 = H - inset
        y0 = y1 - pill_h

        draw.rounded_rectangle(
            [x0, y0, x0 + pill_w, y1],
            radius=pill_h // 2,
            fill=(8, 12, 22, 148),
            outline=_rgba(accent, 95),
            width=max(1, int(1.2 * S)),
        )
        dot_cx = x0 + pad_x + dot_r
        dot_cy = (y0 + y1) / 2
        draw.ellipse([dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r], fill=_rgba(accent, 230))
        tx = dot_cx + dot_r + int(6 * S) - bbox[0]
        ty = y0 + (pill_h - th) / 2 - bbox[1]
        draw.text((tx, ty), text, font=font, fill=_rgba(text_rgb, 215))

    def _extra_line(self, snap: SensorSnapshot) -> str:
        parts = []
        if snap.liquid_temp_c is not None:
            parts.append(f"LIQUID {snap.liquid_temp_c:.1f}°C")
        if snap.pump_rpm:
            parts.append(f"PUMP {snap.pump_rpm} RPM")
        if snap.gpu_power_w is not None:
            parts.append(f"GPU {int(round(snap.gpu_power_w))}W")
        if snap.gpu_mem_used_mb is not None and len(parts) < 2:
            parts.append(f"VRAM {snap.gpu_mem_used_mb / 1024.0:.1f}G")
        if not parts and snap.cpu_freq_mhz:
            parts.append(f"{snap.cpu_freq_mhz / 1000.0:.2f} GHz")
        return "  ·  ".join(parts[:2])

    def _draw_cyber_ring(self, draw: ImageDraw.ImageDraw, W: int, H: int, S: float, fscale: float, dy: int,
                         snap: SensorSnapshot, accent, second, text_rgb) -> None:
        cfg = self.config
        cx, cy = W / 2, H / 2
        pad = int(20 * S)
        ring_w = max(4, int(13 * S))
        box = [pad, pad, W - pad, H - pad]

        # Nền đĩa mờ ở tâm để số luôn nổi trên mọi video
        r_panel = int(172 * S)
        draw.ellipse([cx - r_panel, cy - r_panel, cx + r_panel, cy + r_panel], fill=(10, 14, 24, 138))
        draw.ellipse([cx - r_panel, cy - r_panel, cx + r_panel, cy + r_panel], outline=_rgba(accent, 75), width=max(2, int(2 * S)))

        cpu_main, cpu_sub, cpu_r = _metric_value_and_ratio(snap.cpu_temp_c, snap.cpu_percent, cfg["cpu_metric"])
        gpu_main, gpu_sub, gpu_r = _metric_value_and_ratio(snap.gpu_temp_c, snap.gpu_percent, cfg["gpu_metric"])

        # Cung trái: CPU (115° -> 245°), cung phải: GPU (-65° -> 65°)
        if cfg["show_cpu"]:
            draw.arc(box, 118, 242, fill=(255, 255, 255, 45), width=ring_w)
            if cpu_r > 0.01:
                span = 124 * cpu_r
                draw.arc(box, 242 - span, 242, fill=_rgba(accent, 245), width=ring_w)

        if cfg["show_gpu"]:
            draw.arc(box, -62, 62, fill=(255, 255, 255, 45), width=ring_w)
            if gpu_r > 0.01:
                span = 124 * gpu_r
                draw.arc(box, -62, -62 + span, fill=_rgba(second, 245), width=ring_w)

        # Cung dưới: RAM (68° -> 112°)
        if cfg["show_ram"]:
            inner_pad = pad + int(18 * S)
            ibox = [inner_pad, inner_pad, W - inner_pad, H - inner_pad]
            draw.arc(ibox, 66, 114, fill=(255, 255, 255, 40), width=max(3, int(7 * S)))
            ram_r = max(0.0, min(1.0, snap.ram_percent / 100.0))
            if ram_r > 0.01:
                draw.arc(ibox, 66, 66 + 48 * ram_r, fill=(170, 220, 255, 220), width=max(3, int(7 * S)))

        # Tiêu đề + đồng hồ phía trên
        title = str(cfg.get("custom_title") or "").strip()
        if title:
            _draw_centered(draw, (cx, cy - 118 * S + dy), title.upper(),
                           _get_font(int(15 * S * fscale), bold=True), _rgba(accent, 235))

        if cfg["show_clock"]:
            now_str = datetime.now().strftime("%H:%M:%S")
            _draw_centered(draw, (cx, cy - 86 * S + dy), now_str,
                           _get_font(int(24 * S * fscale), bold=True), _rgba(text_rgb, 245))

        # Cột đôi CPU | GPU ở giữa
        if cfg["show_cpu"] and cfg["show_gpu"]:
            draw.line([(cx, cy - 42 * S + dy), (cx, cy + 52 * S + dy)], fill=(255, 255, 255, 55), width=max(2, int(2 * S)))
            lx, rx = cx - 78 * S, cx + 78 * S
            _draw_centered(draw, (lx, cy - 34 * S + dy), "CPU", _get_font(int(15 * S * fscale), bold=True), _rgba(accent, 240))
            _draw_centered(draw, (lx, cy + 8 * S + dy), cpu_main, _get_font(int(48 * S * fscale), bold=True), _rgba(text_rgb, 255))
            _draw_centered(draw, (lx, cy + 50 * S + dy), cpu_sub, _get_font(int(17 * S * fscale), bold=False), (200, 215, 230, 225))

            _draw_centered(draw, (rx, cy - 34 * S + dy), "GPU", _get_font(int(15 * S * fscale), bold=True), _rgba(second, 240))
            _draw_centered(draw, (rx, cy + 8 * S + dy), gpu_main, _get_font(int(48 * S * fscale), bold=True), _rgba(text_rgb, 255))
            _draw_centered(draw, (rx, cy + 50 * S + dy), gpu_sub, _get_font(int(17 * S * fscale), bold=False), (200, 215, 230, 225))
        elif cfg["show_cpu"] or cfg["show_gpu"]:
            is_cpu = bool(cfg["show_cpu"])
            lbl = "CPU" if is_cpu else "GPU"
            col = accent if is_cpu else second
            m_val, s_val = (cpu_main, cpu_sub) if is_cpu else (gpu_main, gpu_sub)
            _draw_centered(draw, (cx, cy - 36 * S + dy), lbl, _get_font(int(17 * S * fscale), bold=True), _rgba(col, 240))
            _draw_centered(draw, (cx, cy + 10 * S + dy), m_val, _get_font(int(62 * S * fscale), bold=True), _rgba(text_rgb, 255))
            _draw_centered(draw, (cx, cy + 58 * S + dy), s_val, _get_font(int(19 * S * fscale)), (210, 220, 235, 230))

        # Dòng RAM & thông số phụ phía dưới
        if cfg["show_ram"]:
            ram_txt = f"RAM {snap.ram_used_gb:.1f}/{snap.ram_total_gb:.0f} GB ({int(round(snap.ram_percent))}%)"
            _draw_centered(draw, (cx, cy + 96 * S + dy), ram_txt,
                           _get_font(int(15 * S * fscale), bold=True), (220, 235, 250, 235))

        if cfg["show_extra"]:
            extra = self._extra_line(snap)
            if extra:
                _draw_centered(draw, (cx, cy + 124 * S + dy), extra,
                               _get_font(int(13 * S * fscale)), (170, 195, 215, 215))

    def _draw_minimal_hud(self, draw: ImageDraw.ImageDraw, W: int, H: int, S: float, fscale: float, dy: int,
                          snap: SensorSnapshot, accent, second, text_rgb) -> None:
        cfg = self.config
        cx = W / 2

        # Thanh pill mảnh ở đỉnh: Tiêu đề + Giờ
        title = str(cfg.get("custom_title") or "").strip()
        clock = datetime.now().strftime("%H:%M") if cfg["show_clock"] else ""
        top_items = [x for x in (title, clock) if x]
        if top_items:
            top_txt = "   ·   ".join(top_items)
            pw, ph = int(280 * S), int(34 * S)
            ty = int(22 * S)
            draw.rounded_rectangle([cx - pw / 2, ty, cx + pw / 2, ty + ph], radius=ph // 2,
                                   fill=(10, 14, 22, 165), outline=_rgba(accent, 90), width=max(1, int(1.5 * S)))
            _draw_centered(draw, (cx, ty + ph / 2), top_txt,
                           _get_font(int(15 * S * fscale), bold=True), _rgba(text_rgb, 245))

        # Thanh dock kính mờ ở đáy để khoe trọn video ở giữa
        cards = []
        if cfg["show_cpu"]:
            m, s, _ = _metric_value_and_ratio(snap.cpu_temp_c, snap.cpu_percent, cfg["cpu_metric"])
            cards.append(("CPU", m, s, accent))
        if cfg["show_gpu"]:
            m, s, _ = _metric_value_and_ratio(snap.gpu_temp_c, snap.gpu_percent, cfg["gpu_metric"])
            cards.append(("GPU", m, s, second))
        if cfg["show_ram"]:
            cards.append(("RAM", f"{int(round(snap.ram_percent))}%", f"{snap.ram_used_gb:.1f}G", (160, 215, 255)))

        if not cards:
            return

        dock_w = int(min(436 * S, (132 * len(cards) + 28) * S))
        dock_h = int(86 * S)
        by = H - dock_h - int(22 * S) + dy
        draw.rounded_rectangle([cx - dock_w / 2, by, cx + dock_w / 2, by + dock_h],
                               radius=int(22 * S), fill=(8, 12, 20, 182),
                               outline=(255, 255, 255, 55), width=max(1, int(1.5 * S)))

        col_w = dock_w / len(cards)
        x0 = cx - dock_w / 2
        for idx, (lbl, val, sub, col) in enumerate(cards):
            ix = x0 + col_w * (idx + 0.5)
            if idx > 0:
                sx = x0 + col_w * idx
                draw.line([(sx, by + 16 * S), (sx, by + dock_h - 16 * S)], fill=(255, 255, 255, 40), width=max(1, int(1.5 * S)))
            _draw_centered(draw, (ix, by + 18 * S), lbl, _get_font(int(13 * S * fscale), bold=True), _rgba(col, 245))
            _draw_centered(draw, (ix, by + 46 * S), val, _get_font(int(28 * S * fscale), bold=True), _rgba(text_rgb, 255))
            _draw_centered(draw, (ix, by + 71 * S), sub, _get_font(int(12 * S * fscale)), (195, 210, 225, 220))

    def _draw_dual_gauge(self, draw: ImageDraw.ImageDraw, W: int, H: int, S: float, fscale: float, dy: int,
                         snap: SensorSnapshot, accent, second, text_rgb) -> None:
        cfg = self.config
        cx, cy = W / 2, H / 2 + dy

        # Header
        title = str(cfg.get("custom_title") or "").strip()
        if title:
            _draw_centered(draw, (cx, 44 * S), title.upper(), _get_font(int(16 * S * fscale), bold=True), _rgba(accent, 240))
        if cfg["show_clock"]:
            _draw_centered(draw, (cx, 74 * S), datetime.now().strftime("%H:%M:%S"),
                           _get_font(int(22 * S * fscale), bold=True), _rgba(text_rgb, 240))

        # 2 đồng hồ tròn trái & phải
        r = int(94 * S)
        gw = max(4, int(11 * S))
        gauges = []
        if cfg["show_cpu"]:
            gauges.append(("CPU", *_metric_value_and_ratio(snap.cpu_temp_c, snap.cpu_percent, cfg["cpu_metric"]), accent))
        if cfg["show_gpu"]:
            gauges.append(("GPU", *_metric_value_and_ratio(snap.gpu_temp_c, snap.gpu_percent, cfg["gpu_metric"]), second))

        positions = [cx] if len(gauges) == 1 else [cx - 114 * S, cx + 114 * S]
        for gx, (lbl, main_v, sub_v, ratio, col) in zip(positions, gauges):
            gy = cy + 8 * S
            draw.ellipse([gx - r, gy - r, gx + r, gy + r], fill=(10, 14, 24, 165))
            arc_box = [gx - r + 6 * S, gy - r + 6 * S, gx + r - 6 * S, gy + r - 6 * S]
            draw.arc(arc_box, 135, 405, fill=(255, 255, 255, 45), width=gw)
            if ratio > 0.01:
                draw.arc(arc_box, 135, 135 + 270 * ratio, fill=_rgba(col, 250), width=gw)
            _draw_centered(draw, (gx, gy - 38 * S), lbl, _get_font(int(15 * S * fscale), bold=True), _rgba(col, 245))
            _draw_centered(draw, (gx, gy + 4 * S), main_v, _get_font(int(40 * S * fscale), bold=True), _rgba(text_rgb, 255))
            _draw_centered(draw, (gx, gy + 44 * S), sub_v, _get_font(int(15 * S * fscale)), (200, 215, 230, 225))

        # Thanh đáy RAM + Extra
        footer_parts = []
        if cfg["show_ram"]:
            footer_parts.append(f"RAM {int(round(snap.ram_percent))}% ({snap.ram_used_gb:.1f}G)")
        if cfg["show_extra"]:
            ex = self._extra_line(snap)
            if ex:
                footer_parts.append(ex)
        if footer_parts:
            fw, fh = int(380 * S), int(38 * S)
            fy = H - int(66 * S)
            draw.rounded_rectangle([cx - fw / 2, fy, cx + fw / 2, fy + fh], radius=fh // 2,
                                   fill=(10, 14, 24, 170), outline=(255, 255, 255, 45), width=max(1, int(1.5 * S)))
            _draw_centered(draw, (cx, fy + fh / 2), "  ·  ".join(footer_parts),
                           _get_font(int(14 * S * fscale), bold=True), (225, 235, 248, 235))

    def _draw_clean_clock(self, draw: ImageDraw.ImageDraw, W: int, H: int, S: float, fscale: float, dy: int,
                          snap: SensorSnapshot, accent, second, text_rgb) -> None:
        cfg = self.config
        cx, cy = W / 2, H / 2 + dy
        now = datetime.now()

        title = str(cfg.get("custom_title") or "").strip()
        if title:
            _draw_centered(draw, (cx, cy - 135 * S), title.upper(),
                           _get_font(int(16 * S * fscale), bold=True), _rgba(accent, 235))

        if cfg["show_clock"]:
            _draw_centered(draw, (cx, cy - 52 * S), now.strftime("%H:%M"),
                           _get_font(int(96 * S * fscale), bold=True), _rgba(text_rgb, 252))
            _draw_centered(draw, (cx, cy + 16 * S), now.strftime("%a, %d %b %Y"),
                           _get_font(int(18 * S * fscale)), (205, 220, 235, 230))

        # Thanh thông số gọn bên dưới đồng hồ
        bars = []
        if cfg["show_cpu"]:
            m, _, r = _metric_value_and_ratio(snap.cpu_temp_c, snap.cpu_percent, cfg["cpu_metric"])
            bars.append(("CPU", m, r, accent))
        if cfg["show_gpu"]:
            m, _, r = _metric_value_and_ratio(snap.gpu_temp_c, snap.gpu_percent, cfg["gpu_metric"])
            bars.append(("GPU", m, r, second))
        if cfg["show_ram"]:
            bars.append(("RAM", f"{int(round(snap.ram_percent))}%", snap.ram_percent / 100.0, (145, 210, 255)))

        bw = int(310 * S)
        y_start = cy + 62 * S
        for i, (lbl, val_str, ratio, col) in enumerate(bars):
            by = y_start + i * int(36 * S)
            x0, x1 = cx - bw / 2, cx + bw / 2
            draw.rounded_rectangle([x0 - 12 * S, by - 13 * S, x1 + 12 * S, by + 15 * S],
                                   radius=int(10 * S), fill=(8, 12, 20, 155))
            draw.text((x0, by - 10 * S), lbl, font=_get_font(int(14 * S * fscale), bold=True), fill=_rgba(col, 245))
            # progress bar ở giữa
            px0, px1 = x0 + 58 * S, x1 - 64 * S
            draw.rounded_rectangle([px0, by - 4 * S, px1, by + 6 * S], radius=int(5 * S), fill=(255, 255, 255, 45))
            fill_w = max(0.0, min(1.0, ratio)) * (px1 - px0)
            if fill_w > 2:
                draw.rounded_rectangle([px0, by - 4 * S, px0 + fill_w, by + 6 * S], radius=int(5 * S), fill=_rgba(col, 245))
            draw.text((x1 - 50 * S, by - 10 * S), val_str,
                      font=_get_font(int(14 * S * fscale), bold=True), fill=_rgba(text_rgb, 250))

    # -------------------------------------------------------------- apply --
    def apply(self, frame_bgr: np.ndarray, snap: SensorSnapshot) -> np.ndarray:
        """Trộn lớp phủ HUD + watermark (và độ tối nền / mặt nạ tròn nếu bật) lên khung BGR."""
        cfg = self.config
        hud_on = bool(cfg.get("enabled", True))
        wm_on = bool(cfg.get("show_watermark", True) and str(cfg.get("watermark_text") or "").strip())
        if not hud_on and not wm_on:
            if cfg.get("round_mask"):
                return (frame_bgr.astype(np.float32) * self._ensure_round_mask()).astype(np.uint8)
            return frame_bgr

        now_sec = int(time.time())
        key = self._make_key(snap, now_sec)
        if key != self._cache_key or self._hud_bgr is None:
            rgba = np.asarray(self._render_hud_rgba(snap), dtype=np.uint8)
            self._hud_bgr = rgba[..., [2, 1, 0]].astype(np.float32)
            alpha = (rgba[..., 3:4].astype(np.float32)) / 255.0
            self._hud_alpha = alpha
            self._inv_alpha = 1.0 - alpha
            self._cache_key = key

        base = frame_bgr.astype(np.float32)
        dim = float(cfg.get("dim_background", 0.0)) if hud_on else 0.0
        if dim > 0.005:
            base *= (1.0 - dim)

        out = base * self._inv_alpha + self._hud_bgr * self._hud_alpha
        if cfg.get("round_mask"):
            out *= self._ensure_round_mask()
        return np.clip(out, 0, 255).astype(np.uint8)
