"""
AIO LCD Studio — Web UI local điều khiển màn hình Valkyrie B360-GT (và các tản AIO khác).

Chạy nhanh:
    python web_app.py
    python main.py --web --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.stream_service import StreamService  # noqa: E402

log = logging.getLogger("aio.web")
WEB_DIR = os.path.join(ROOT, "web")


class BrightnessReq(BaseModel):
    brightness: int


class AutostartReq(BaseModel):
    enabled: bool


class StreamStartReq(BaseModel):
    simulate: Optional[bool] = None


class DeviceUpdateReq(BaseModel):
    device: Optional[str] = None
    simulate: Optional[bool] = None
    driver_options: Optional[Dict[str, Any]] = None


def create_app(config_path: Optional[str] = None, auto_start_stream: bool = True) -> FastAPI:
    cfg_path = config_path or os.path.join(ROOT, "config.json")
    service = StreamService(cfg_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        service.startup(auto_start_stream=auto_start_stream)
        try:
            yield
        finally:
            service.shutdown()

    app = FastAPI(title="AIO LCD Studio — Valkyrie B360-GT", lifespan=lifespan)
    app.state.service = service

    @app.get("/", response_class=HTMLResponse)
    def index():
        index_path = os.path.join(WEB_DIR, "index.html")
        if not os.path.isfile(index_path):
            raise HTTPException(404, "Thiếu file giao diện web/index.html")
        return FileResponse(index_path, media_type="text/html; charset=utf-8")

    @app.get("/api/status")
    def api_status():
        return service.get_status()

    @app.post("/api/stream/start")
    def api_start(req: Optional[StreamStartReq] = None):
        return service.start_stream(simulate=req.simulate if req else None)

    @app.post("/api/stream/stop")
    def api_stop():
        return service.stop_stream()

    @app.post("/api/brightness")
    def api_brightness(req: BrightnessReq):
        val = service.set_brightness(req.brightness)
        return {"brightness": val}

    @app.post("/api/overlay")
    def api_overlay(patch: Dict[str, Any]):
        updated = service.update_overlay(patch)
        return {"overlay": updated}

    @app.post("/api/media")
    def api_media(patch: Dict[str, Any]):
        updated = service.update_media(patch)
        return {"media": updated}

    @app.get("/api/media/list")
    def api_media_list():
        return {"items": service.list_media(), "current": service.get_config()["media"].get("source")}

    @app.post("/api/media/upload")
    async def api_media_upload(file: UploadFile = File(...), activate: bool = True):
        if not file.filename:
            raise HTTPException(400, "Thiếu tên file")
        content = await file.read()
        if not content:
            raise HTTPException(400, "File rỗng")
        try:
            saved = service.save_uploaded_media(file.filename, content)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if activate:
            service.update_media({"source": saved["id"]})
        return {"saved": saved, "items": service.list_media()}

    @app.delete("/api/media")
    def api_media_delete(id: str):
        ok = service.delete_media(id)
        if not ok:
            raise HTTPException(400, "Không thể xóa nguồn media này")
        return {"deleted": id, "items": service.list_media()}

    @app.post("/api/device")
    def api_device(req: DeviceUpdateReq):
        return service.update_device(device=req.device, simulate=req.simulate, driver_options=req.driver_options)

    @app.post("/api/autostart")
    def api_autostart(req: AutostartReq):
        try:
            state = service.set_autostart(req.enabled, port=getattr(app.state, "port", 8765))
        except Exception as exc:
            raise HTTPException(400, str(exc))
        return {"autostart": state}

    @app.get("/api/preview.jpg")
    def api_preview_jpg():
        jpg = service.get_preview_jpeg()
        return Response(content=jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/preview.mjpeg")
    async def api_preview_mjpeg(request: Request):
        async def gen():
            while not await request.is_disconnected():
                jpg = service.get_preview_jpeg()
                if jpg:
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                        + jpg
                        + b"\r\n"
                    )
                await asyncio.sleep(0.12)

        return StreamingResponse(
            gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    return app


def _is_port_open(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((check_host, port)) == 0


def run_web_server(
    config_path: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    auto_start_stream: bool = True,
) -> None:
    import uvicorn

    url = f"http://{host}:{port}"
    if _is_port_open(host, port):
        log.info("AIO LCD Studio đã chạy sẵn tại %s — đang mở trình duyệt.", url)
        if open_browser:
            webbrowser.open(url)
        return

    log.info("Khởi động AIO LCD Studio tại %s", url)
    if open_browser:
        threading.Timer(0.9, lambda: webbrowser.open(url)).start()

    app = create_app(config_path=config_path, auto_start_stream=auto_start_stream)
    app.state.port = port
    # Khi chạy ngầm bằng pythonw.exe (stdout/stderr = None), tắt log_config mặc định của uvicorn để tránh lỗi isatty().
    uvicorn.run(app, host=host, port=port, log_level="warning", log_config=None, timeout_graceful_shutdown=2)


def _setup_logging() -> None:
    log_path = os.path.join(ROOT, "aio_lcd.log")
    windowless = sys.stdout is None or sys.stderr is None
    if windowless:
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream
        handlers = [logging.StreamHandler(stream)]
    else:
        handlers = [logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler(sys.stderr)]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="AIO LCD Studio — Web UI điều khiển màn hình B360-GT")
    p.add_argument("-c", "--config", default=os.path.join(ROOT, "config.json"), help="đường dẫn config.json")
    p.add_argument("--host", default="127.0.0.1", help="địa chỉ lắng nghe (mặc định 127.0.0.1)")
    p.add_argument("-p", "--port", type=int, default=8765, help="cổng HTTP (mặc định 8765)")
    p.add_argument("--no-browser", action="store_true", help="không tự mở trình duyệt")
    p.add_argument("--no-autostart", action="store_true", help="không tự kết nối USB khi khởi động")
    args = p.parse_args(argv)

    _setup_logging()
    run_web_server(
        config_path=args.config,
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        auto_start_stream=not args.no_autostart,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
