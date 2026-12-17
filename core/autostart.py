"""
Quản lý tự khởi động ngầm cùng Windows (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run).

Chạy bằng `pythonw.exe` + `--no-browser` để khi bật máy:
  - Không hiện cửa sổ CMD đen.
  - Không tự bung tab trình duyệt làm phiền.
  - Tự kết nối USB màn hình B360-GT và phát giao diện đã lưu trong `config.json`.
"""

from __future__ import annotations

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REG_NAME = "AIO_LCD_Studio"


def _find_pythonw(root_dir: str) -> str:
    venv_pyw = os.path.join(root_dir, ".venv", "Scripts", "pythonw.exe")
    if os.path.isfile(venv_pyw):
        return venv_pyw
    exe_dir = os.path.dirname(sys.executable)
    sys_pyw = os.path.join(exe_dir, "pythonw.exe")
    if os.path.isfile(sys_pyw):
        return sys_pyw
    return sys.executable


def build_autostart_command(root_dir: str, port: int = 8765) -> str:
    root_dir = os.path.abspath(root_dir)
    pyw = _find_pythonw(root_dir)
    script = os.path.join(root_dir, "web_app.py")
    return f'"{pyw}" "{script}" --no-browser --port {int(port)}'


def is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_REG_NAME)
            return bool(val and str(val).strip())
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_autostart(enabled: bool, root_dir: str, port: int = 8765) -> bool:
    if sys.platform != "win32":
        raise RuntimeError("Tự khởi động qua Registry chỉ hỗ trợ trên Windows.")
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = build_autostart_command(root_dir, port=port)
            winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, APP_REG_NAME)
            except FileNotFoundError:
                pass
    return is_autostart_enabled()
