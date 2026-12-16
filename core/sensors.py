"""
Bộ thu thập cảm biến hệ thống cho màn hình LCD AIO (core/sensors.py).

Kết quả kiểm chứng phần cứng Valkyrie B360-GT (USB 374A:A005 - Vk-Copl-08):
  - Mạch màn hình chỉ trả về thông số panel (0x0001: 480x480 RGB565) và firmware/SN (0x0004),
    KHÔNG có cảm biến nhiệt độ nước hay vòng tua bơm trên kênh USB của màn (phần mềm gốc
    Myth.Cool cũng đọc cảm biến từ bo mạch chủ/CPU/GPU qua HWiNFO).

Thứ tự nguồn cảm biến hỗ trợ:
  1. CPU % / xung nhịp / RAM / mạng : `psutil`
  2. GPU NVIDIA (nhiệt độ, tải, VRAM, quạt, điện năng) : `pynvml` (`nvidia-ml-py`), fallback `nvidia-smi`
  3. Nhiệt độ CPU / vòng tua quạt & bơm / nhiệt độ nước (nếu có):
     - HWiNFO64 Shared Memory (`Global\\HWiNFO_SENS_SM2` / `HWiNFO_SENS_SM2`)
     - LibreHardwareMonitor / OpenHardwareMonitor Web Server (`http://127.0.0.1:8085/data.json`)
       hoặc WMI (`root\\LibreHardwareMonitor`, `root\\OpenHardwareMonitor`)
     - `psutil.sensors_temperatures()` (Linux)
     - Windows ACPI ThermalZone (`Win32_PerfFormattedData_Counters_ThermalZoneInformation`)
"""

from __future__ import annotations

import ctypes
import json
import logging
import platform
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)


@dataclass
class SensorSnapshot:
    timestamp: float = 0.0
    cpu_name: str = "CPU"
    cpu_percent: float = 0.0
    cpu_freq_mhz: float = 0.0
    cpu_temp_c: Optional[float] = None
    cpu_temp_source: str = "none"
    cpu_power_w: Optional[float] = None

    gpu_name: str = "GPU"
    gpu_percent: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_mem_used_mb: Optional[float] = None
    gpu_mem_total_mb: Optional[float] = None
    gpu_mem_percent: Optional[float] = None
    gpu_fan_percent: Optional[float] = None
    gpu_power_w: Optional[float] = None

    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0
    ram_percent: float = 0.0

    liquid_temp_c: Optional[float] = None
    pump_rpm: Optional[int] = None
    fan_rpm: Optional[int] = None

    net_up_kbps: float = 0.0
    net_down_kbps: float = 0.0

    sources: List[str] = field(default_factory=list)
    screen_has_onboard_sensors: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
#  Tên CPU (đọc 1 lần)                                                         #
# --------------------------------------------------------------------------- #
def _detect_cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if name and str(name).strip():
                    return str(name).strip()
        except Exception:
            pass
    return platform.processor() or "CPU"


# --------------------------------------------------------------------------- #
#  HWiNFO64 Shared Memory (`HWiNFO_SENSORS_SHARED_MEM2`)                       #
# --------------------------------------------------------------------------- #
_HWINFO_MAGIC = b"HWiS"
_FILE_MAP_READ = 0x0004


def _read_win32_shared_memory(name: str, max_bytes: int = 512 * 1024) -> Optional[bytes]:
    """Đọc Named Shared Memory trên Windows bằng Win32 API (hỗ trợ cả Global\\ prefix)."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenFileMappingW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenFileMappingW.restype = ctypes.c_void_p
    kernel32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
    kernel32.MapViewOfFile.restype = ctypes.c_void_p
    kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.OpenFileMappingW(_FILE_MAP_READ, 0, name)
    if not handle:
        return None
    try:
        ptr = kernel32.MapViewOfFile(handle, _FILE_MAP_READ, 0, 0, 0)
        if not ptr:
            return None
        try:
            header = ctypes.string_at(ptr, 44)
            if header[:4] != _HWINFO_MAGIC:
                return None
            _, _, _, _, off_s, sz_s, num_s, off_r, sz_r, num_r = struct.unpack_from("<4sIIqIIIIII", header, 0)
            total = max(off_s + sz_s * num_s, off_r + sz_r * num_r)
            if total <= 44 or total > max_bytes:
                return None
            return ctypes.string_at(ptr, total)
        finally:
            kernel32.UnmapViewOfFile(ptr)
    finally:
        kernel32.CloseHandle(handle)


def read_hwinfo_shared_memory() -> Dict[str, Any]:
    """Đọc nhiệt độ CPU, nước, vòng tua bơm/quạt từ HWiNFO64 Shared Memory nếu đang bật."""
    raw = None
    for name in ("Global\\HWiNFO_SENS_SM2", "Local\\HWiNFO_SENS_SM2", "HWiNFO_SENS_SM2"):
        raw = _read_win32_shared_memory(name)
        if raw:
            break
    if not raw:
        return {}

    try:
        _, _, _, _, _, _, _, off_r, sz_r, num_r = struct.unpack_from("<4sIIqIIIIII", raw, 0)
        out: Dict[str, Any] = {}
        for i in range(num_r):
            pos = off_r + i * sz_r
            if pos + 312 > len(raw):
                break
            r_type = struct.unpack_from("<I", raw, pos)[0]
            label = raw[pos + 16:pos + 144].split(b"\x00", 1)[0].decode("latin1", "ignore").lower()
            unit = raw[pos + 272:pos + 288].split(b"\x00", 1)[0].decode("latin1", "ignore").lower()
            val = struct.unpack_from("<d", raw, pos + 288)[0]

            # r_type: 1=Temp, 3=Fan, 5=Power
            if r_type == 1 or "c" in unit:
                if any(k in label for k in ("cpu package", "cpu (tctl/tdie)", "core max", "cpuia")):
                    if "cpu_temp_c" not in out and 5.0 < val < 130.0:
                        out["cpu_temp_c"] = round(val, 1)
                elif any(k in label for k in ("liquid", "coolant", "water", "t_sensor", "aio temp")):
                    if "liquid_temp_c" not in out and 5.0 < val < 100.0:
                        out["liquid_temp_c"] = round(val, 1)
            elif r_type == 3 or "rpm" in unit:
                if "pump" in label or "aio" in label:
                    if val > 0:
                        out["pump_rpm"] = int(round(val))
                elif "cpu" in label and "fan_rpm" not in out and val > 0:
                    out["fan_rpm"] = int(round(val))
            elif r_type == 5 and "cpu package power" in label and val >= 0:
                out["cpu_power_w"] = round(val, 1)
        return out
    except Exception as exc:
        log.debug("Lỗi đọc HWiNFO SM2: %s", exc)
        return {}


# --------------------------------------------------------------------------- #
#  LibreHardwareMonitor HTTP JSON (nếu người dùng bật Remote Web Server 8085)  #
# --------------------------------------------------------------------------- #
def _walk_lhm_nodes(node: Dict[str, Any], out: Dict[str, Any]) -> None:
    text = str(node.get("Text", "")).lower()
    val_str = str(node.get("Value", ""))
    if val_str and val_str != "-":
        num_part = val_str.split()[0].replace(",", ".")
        try:
            num = float(num_part)
        except ValueError:
            num = None
        if num is not None:
            if "°c" in val_str.lower():
                if any(k in text for k in ("cpu package", "core max", "tctl/tdie", "cpu total")):
                    out.setdefault("cpu_temp_c", round(num, 1))
                elif any(k in text for k in ("liquid", "coolant", "water")):
                    out.setdefault("liquid_temp_c", round(num, 1))
            elif "rpm" in val_str.lower() and num > 0:
                if "pump" in text or "aio" in text:
                    out.setdefault("pump_rpm", int(round(num)))
                elif "cpu" in text or "fan #1" in text:
                    out.setdefault("fan_rpm", int(round(num)))
            elif " w" in val_str.lower() and "cpu package" in text:
                out.setdefault("cpu_power_w", round(num, 1))
    for child in node.get("Children", []) or []:
        if isinstance(child, dict):
            _walk_lhm_nodes(child, out)


def read_lhm_http(url: str = "http://127.0.0.1:8085/data.json", timeout: float = 0.25) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        out: Dict[str, Any] = {}
        _walk_lhm_nodes(data, out)
        return out
    except Exception:
        return {}


# --------------------------------------------------------------------------- #
#  GPU NVIDIA (NVML ưu tiên, fallback nvidia-smi)                              #
# --------------------------------------------------------------------------- #
class _NvidiaReader:
    def __init__(self) -> None:
        self._nvml = None
        self._handle = None
        self._name = "GPU"
        self._failed_nvml = False
        self._last_smi_ts = 0.0
        self._cached: Dict[str, Any] = {}

    def _init_nvml(self) -> bool:
        if self._nvml is not None:
            return True
        if self._failed_nvml:
            return False
        try:
            import pynvml  # từ gói nvidia-ml-py

            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8", "ignore")
            self._nvml = pynvml
            self._handle = handle
            self._name = str(name)
            return True
        except Exception as exc:
            log.debug("NVML không khả dụng, sẽ thử nvidia-smi: %s", exc)
            self._failed_nvml = True
            return False

    def read(self) -> Dict[str, Any]:
        if self._init_nvml():
            nvml, h = self._nvml, self._handle
            out: Dict[str, Any] = {"gpu_name": self._name, "_source": "nvml"}
            try:
                out["gpu_temp_c"] = float(nvml.nvmlDeviceGetTemperature(h, nvml.NVML_TEMPERATURE_GPU))
            except Exception:
                pass
            try:
                util = nvml.nvmlDeviceGetUtilizationRates(h)
                out["gpu_percent"] = float(util.gpu)
            except Exception:
                pass
            try:
                mem = nvml.nvmlDeviceGetMemoryInfo(h)
                used = mem.used / 1048576.0
                total = max(1.0, mem.total / 1048576.0)
                out["gpu_mem_used_mb"] = round(used, 0)
                out["gpu_mem_total_mb"] = round(total, 0)
                out["gpu_mem_percent"] = round(used * 100.0 / total, 1)
            except Exception:
                pass
            try:
                out["gpu_fan_percent"] = float(nvml.nvmlDeviceGetFanSpeed(h))
            except Exception:
                pass
            try:
                out["gpu_power_w"] = round(nvml.nvmlDeviceGetPowerUsage(h) / 1000.0, 1)
            except Exception:
                pass
            return out

        # Fallback: gọi nvidia-smi tối đa mỗi 2 giây để không tốn CPU.
        now = time.monotonic()
        if now - self._last_smi_ts < 2.0:
            return dict(self._cached)
        self._last_smi_ts = now
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,fan.speed,power.draw",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=1.5,
                creationflags=flags,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.splitlines()[0].split(",")]
                if len(parts) >= 5:
                    def _f(s: str) -> Optional[float]:
                        try:
                            return float(s)
                        except ValueError:
                            return None

                    used, total = _f(parts[3]), _f(parts[4])
                    self._cached = {
                        "gpu_name": parts[0],
                        "gpu_temp_c": _f(parts[1]),
                        "gpu_percent": _f(parts[2]),
                        "gpu_mem_used_mb": used,
                        "gpu_mem_total_mb": total,
                        "gpu_mem_percent": round(used * 100.0 / total, 1) if (used is not None and total) else None,
                        "gpu_fan_percent": _f(parts[5]) if len(parts) > 5 else None,
                        "gpu_power_w": _f(parts[6]) if len(parts) > 6 else None,
                        "_source": "nvidia-smi",
                    }
        except Exception:
            pass
        return dict(self._cached)

    def close(self) -> None:
        if self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml = None


# --------------------------------------------------------------------------- #
#  Windows WMI ThermalZone / LibreHardwareMonitor WMI fallback                 #
# --------------------------------------------------------------------------- #
class _WindowsWmiTempReader:
    """Đọc nhiệt độ CPU qua WMI tối đa mỗi 3 giây (chạy trong luồng cảm biến nền)."""

    def __init__(self) -> None:
        self._last_ts = 0.0
        self._cached: Dict[str, Any] = {}
        self._lhm_check_countdown = 0

    def read(self) -> Dict[str, Any]:
        if sys.platform != "win32":
            return {}
        now = time.monotonic()
        if now - self._last_ts < 3.0:
            return dict(self._cached)
        self._last_ts = now

        # Chỉ kiểm tra WMI LHM/OHM hoặc ThermalZone bằng 1 lệnh PowerShell gọn.
        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "$s = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor | "
            "Where-Object { $_.SensorType -in @('Temperature','Fan','Power') };"
            "if (-not $s) { $s = Get-CimInstance -Namespace root/OpenHardwareMonitor -ClassName Sensor | "
            "Where-Object { $_.SensorType -in @('Temperature','Fan','Power') } };"
            "if ($s) { $s | Select-Object Name,SensorType,Value | ConvertTo-Json -Compress } "
            "else { $t = Get-CimInstance Win32_PerfFormattedData_Counters_ThermalZoneInformation | "
            "Select-Object -First 1 HighPrecisionTemperature,Temperature; "
            "if ($t) { $t | ConvertTo-Json -Compress } }"
        )
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=2.5,
                creationflags=flags,
            )
            txt = (res.stdout or "").strip()
            if not txt:
                return dict(self._cached)
            parsed = json.loads(txt)
            out: Dict[str, Any] = {}
            if isinstance(parsed, list) or (isinstance(parsed, dict) and "SensorType" in parsed):
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    name = str(item.get("Name", "")).lower()
                    stype = str(item.get("SensorType", ""))
                    val = item.get("Value")
                    if val is None:
                        continue
                    v = float(val)
                    if stype == "Temperature" and 5.0 < v < 130.0:
                        if any(k in name for k in ("cpu package", "core max", "tctl", "cpu total")):
                            out.setdefault("cpu_temp_c", round(v, 1))
                        elif any(k in name for k in ("liquid", "coolant", "water")):
                            out.setdefault("liquid_temp_c", round(v, 1))
                    elif stype == "Fan" and v > 0:
                        if "pump" in name or "aio" in name:
                            out.setdefault("pump_rpm", int(round(v)))
                        elif "cpu" in name or "fan #1" in name:
                            out.setdefault("fan_rpm", int(round(v)))
                    elif stype == "Power" and "cpu package" in name:
                        out.setdefault("cpu_power_w", round(v, 1))
                if out:
                    out["_source"] = "lhm-wmi"
            elif isinstance(parsed, dict):
                hp = parsed.get("HighPrecisionTemperature")
                tp = parsed.get("Temperature")
                c = None
                if hp and float(hp) > 2000:
                    c = float(hp) / 10.0 - 273.15
                elif tp and float(tp) > 200:
                    c = float(tp) - 273.15
                if c is not None and 0.0 < c < 125.0:
                    out["cpu_temp_c"] = round(c, 1)
                    out["_source"] = "acpi-thermalzone"
            self._cached = out
        except Exception as exc:
            log.debug("WMI sensor fallback lỗi: %s", exc)
        return dict(self._cached)


# --------------------------------------------------------------------------- #
#  SensorHub — luồng thu thập cảm biến chạy nền                                #
# --------------------------------------------------------------------------- #
class SensorHub:
    """
    Thu thập cảm biến ở luồng nền (mặc định mỗi 1.0s).
    `latest()` trả bản chụp mới nhất ngay lập tức (O(1), không chặn luồng render/USB).
    """

    def __init__(self, interval_sec: float = 1.0, enable_wmi_fallback: bool = True) -> None:
        self.interval_sec = max(0.25, float(interval_sec))
        self.enable_wmi_fallback = bool(enable_wmi_fallback)
        self._cpu_name = _detect_cpu_name()
        self._nvidia = _NvidiaReader()
        self._wmi = _WindowsWmiTempReader()
        self._lock = threading.Lock()
        self._snapshot = SensorSnapshot(cpu_name=self._cpu_name)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_net: Optional[ Any ] = None
        self._last_net_ts: float = 0.0
        self._lhm_http_backoff_until: float = 0.0

        try:
            import psutil

            psutil.cpu_percent(interval=None)  # mồi lần đầu
        except Exception:
            pass

    def poll_once(self) -> SensorSnapshot:
        now = time.time()
        sources: List[str] = []
        snap = SensorSnapshot(timestamp=now, cpu_name=self._cpu_name)

        # 1. psutil: CPU %, xung nhịp, RAM, mạng
        try:
            import psutil

            snap.cpu_percent = round(float(psutil.cpu_percent(interval=None)), 1)
            freq = psutil.cpu_freq()
            if freq and freq.current:
                snap.cpu_freq_mhz = round(float(freq.current), 0)
            vm = psutil.virtual_memory()
            snap.ram_used_gb = round(vm.used / (1024 ** 3), 2)
            snap.ram_total_gb = round(vm.total / (1024 ** 3), 2)
            snap.ram_percent = round(float(vm.percent), 1)
            sources.append("psutil")

            # Mạng
            net = psutil.net_io_counters()
            mono = time.monotonic()
            if net is not None:
                if self._last_net is not None and mono > self._last_net_ts:
                    dt = mono - self._last_net_ts
                    snap.net_up_kbps = round(max(0.0, (net.bytes_sent - self._last_net.bytes_sent) / 1024.0 / dt), 1)
                    snap.net_down_kbps = round(max(0.0, (net.bytes_recv - self._last_net.bytes_recv) / 1024.0 / dt), 1)
                self._last_net = net
                self._last_net_ts = mono

            # Nhiệt độ trên Linux (nếu có)
            if hasattr(psutil, "sensors_temperatures"):
                temps = psutil.sensors_temperatures() or {}
                for entries in temps.values():
                    for entry in entries:
                        if entry.current and 5.0 < entry.current < 130.0:
                            snap.cpu_temp_c = round(float(entry.current), 1)
                            snap.cpu_temp_source = "psutil"
                            break
                    if snap.cpu_temp_c is not None:
                        break
        except Exception as exc:
            log.debug("psutil lỗi: %s", exc)

        # 2. GPU NVIDIA
        gpu = self._nvidia.read()
        if gpu:
            src = gpu.pop("_source", "gpu")
            sources.append(src)
            for k, v in gpu.items():
                if v is not None and hasattr(snap, k):
                    setattr(snap, k, v)

        # 3. HWiNFO64 Shared Memory (nhanh, đọc trực tiếp RAM)
        hw = read_hwinfo_shared_memory()
        if hw:
            sources.append("hwinfo-sm2")
            if "cpu_temp_c" in hw:
                snap.cpu_temp_c = hw["cpu_temp_c"]
                snap.cpu_temp_source = "hwinfo"
            snap.cpu_power_w = hw.get("cpu_power_w", snap.cpu_power_w)
            snap.liquid_temp_c = hw.get("liquid_temp_c", snap.liquid_temp_c)
            snap.pump_rpm = hw.get("pump_rpm", snap.pump_rpm)
            snap.fan_rpm = hw.get("fan_rpm", snap.fan_rpm)

        # 4. LibreHardwareMonitor HTTP (nếu chưa có cpu_temp_c; backoff 10s khi không mở cổng)
        mono = time.monotonic()
        if snap.cpu_temp_c is None and mono >= self._lhm_http_backoff_until:
            lhm = read_lhm_http()
            if lhm:
                sources.append("lhm-http")
                if "cpu_temp_c" in lhm:
                    snap.cpu_temp_c = lhm["cpu_temp_c"]
                    snap.cpu_temp_source = "lhm-http"
                snap.cpu_power_w = lhm.get("cpu_power_w", snap.cpu_power_w)
                snap.liquid_temp_c = lhm.get("liquid_temp_c", snap.liquid_temp_c)
                snap.pump_rpm = lhm.get("pump_rpm", snap.pump_rpm)
                snap.fan_rpm = lhm.get("fan_rpm", snap.fan_rpm)
            else:
                self._lhm_http_backoff_until = mono + 10.0

        # 5. Windows WMI fallback (LibreHardwareMonitor WMI hoặc ACPI ThermalZone)
        if snap.cpu_temp_c is None and self.enable_wmi_fallback:
            wmi_data = self._wmi.read()
            if wmi_data:
                wsrc = wmi_data.pop("_source", "wmi")
                sources.append(wsrc)
                if "cpu_temp_c" in wmi_data:
                    snap.cpu_temp_c = wmi_data["cpu_temp_c"]
                    snap.cpu_temp_source = wsrc
                snap.cpu_power_w = wmi_data.get("cpu_power_w", snap.cpu_power_w)
                snap.liquid_temp_c = wmi_data.get("liquid_temp_c", snap.liquid_temp_c)
                snap.pump_rpm = wmi_data.get("pump_rpm", snap.pump_rpm)
                snap.fan_rpm = wmi_data.get("fan_rpm", snap.fan_rpm)

        snap.sources = sources
        with self._lock:
            self._snapshot = snap
        return snap

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self.poll_once()
            except Exception as exc:
                log.debug("SensorHub poll lỗi: %s", exc)
            elapsed = time.monotonic() - t0
            self._stop.wait(max(0.05, self.interval_sec - elapsed))

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.poll_once()
        self._thread = threading.Thread(target=self._loop, name="sensor-hub", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._nvidia.close()

    def latest(self) -> SensorSnapshot:
        with self._lock:
            return self._snapshot
