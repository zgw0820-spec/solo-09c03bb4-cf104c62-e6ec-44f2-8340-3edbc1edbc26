"""HLS 边缘切流 FastAPI 应用。

路由：
- 页面与静态资源：``/``、``/static/*``
- 边缘 HLS：``/edge/playlist.m3u8``、``/edge/seg/{seq}.ts``、``/edge/download/{seq}``
- 值班 API：``/api/state``、``/api/switch/prepare|commit|cancel``
- 源站控制代理（同源，避免浏览器跨域/直连容器名）：``/api/control/{sid}/{action}``
- 源清单透传：``/api/source/{sid}/playlist``
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .engine import EdgeEngine, SwitchConflict

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def _sources_from_env() -> dict[str, dict[str, str]]:
    return {
        "a": {
            "label": os.getenv("SOURCE_A_LABEL", "源站 A · 主编码器（检修前旧路）"),
            "base_url": os.getenv("SOURCE_A_URL", "http://source-a:8000"),
        },
        "b": {
            "label": os.getenv("SOURCE_B_LABEL", "源站 B · 备用编码器（切换新路）"),
            "base_url": os.getenv("SOURCE_B_URL", "http://source-b:8000"),
        },
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    data_dir = Path(os.getenv("EDGE_DATA_DIR", "/tmp/edge-segments"))
    engine = EdgeEngine(_sources_from_env(), data_dir)
    app.state.engine = engine
    await engine.start()
    try:
        yield
    finally:
        await engine.stop()


app = FastAPI(title="HLS 边缘切流值班台", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def engine() -> EdgeEngine:
    return app.state.engine


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "service": "hls-edge"}


# ---------------------------------------------------------------------------
# 边缘 HLS
# ---------------------------------------------------------------------------

@app.get("/edge/playlist.m3u8")
async def edge_playlist() -> PlainTextResponse:
    return PlainTextResponse(
        engine().playlist_text(),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache", "X-Edge-Window": "3"},
    )


def _segment_response(edge_seq: int, download: bool, found) -> Response:
    if found is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": "edge_segment_not_found", "edge_seq": edge_seq},
        )
    seg, data, storage = found
    headers = {
        "Content-Type": "video/mp2t",
        "ETag": f'"{seg.sha256}"',
        # 地址与内容永久固定：允许激进缓存；归档前后 ETag 与字节完全一致
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Edge-Seq": str(seg.edge_seq),
        "X-Source-Id": seg.source_id,
        "X-Source-Seq": str(seg.source_seq),
        "X-Program-Time": seg.pdt,
        "X-Content-Sha256": seg.sha256,
        # 值班排查用：该段本次由内存/独立TS/归档组文件中的哪一处提供
        "X-Edge-Storage": storage,
    }
    if download:
        headers["Content-Disposition"] = (
            f'attachment; filename="edge-{seg.edge_seq:06d}-source-{seg.source_id}.ts"'
        )
    return Response(content=data, headers=headers)


@app.get("/edge/seg/{edge_seq}.ts")
async def edge_segment(edge_seq: int, dl: int = 0) -> Response:
    # 归档读取含 seek/定长 read，放线程池避免阻塞事件循环
    found = await asyncio.to_thread(engine().get_segment, edge_seq)
    return _segment_response(edge_seq, download=bool(dl), found=found)


@app.get("/edge/download/{edge_seq}")
async def edge_download(edge_seq: int) -> Response:
    found = await asyncio.to_thread(engine().get_segment, edge_seq)
    return _segment_response(edge_seq, download=True, found=found)


# ---------------------------------------------------------------------------
# 值班 API
# ---------------------------------------------------------------------------

@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return engine().state()


class PrepareIn(BaseModel):
    target: str


@app.post("/api/switch/prepare")
async def switch_prepare(body: PrepareIn) -> JSONResponse:
    try:
        state = await engine().prepare_switch(body.target)
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": f"未知源: {body.target}"})
    except SwitchConflict as exc:
        return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
    return JSONResponse({"ok": True, **state})


@app.post("/api/switch/commit")
async def switch_commit() -> JSONResponse:
    try:
        result = await engine().commit_switch()
    except SwitchConflict as exc:
        return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
    return JSONResponse({"ok": True, **result})


@app.post("/api/switch/cancel")
async def switch_cancel() -> JSONResponse:
    try:
        state = await engine().cancel_switch()
    except SwitchConflict as exc:
        return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
    return JSONResponse({"ok": True, **state})


_CONTROL_ACTIONS = {"produce", "latency", "disconnect", "reset"}


@app.post("/api/control/{sid}/{action}")
async def source_control(sid: str, action: str, request: Request) -> JSONResponse:
    if sid not in engine().sources:
        return JSONResponse(status_code=404, content={"ok": False, "error": f"未知源: {sid}"})
    if action not in _CONTROL_ACTIONS:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"不支持的控制动作: {action}"})
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        status, body = await engine().control_call(sid, action, payload if isinstance(payload, dict) else {})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": f"边缘无法连接源站控制面: {type(exc).__name__}: {exc}"},
        )
    return JSONResponse(status_code=status, content=body)


@app.get("/api/source/{sid}/playlist")
async def source_playlist_proxy(sid: str) -> Response:
    if sid not in engine().sources:
        return JSONResponse(status_code=404, content={"ok": False, "error": f"未知源: {sid}"})
    try:
        status, text = await engine().fetch_source_playlist_text(sid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})
    return PlainTextResponse(text, status_code=status, media_type="application/vnd.apple.mpegurl",
                             headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------------------
# 归档（退窗分片按边缘发布顺序 8 段一组的组合数据文件）
# ---------------------------------------------------------------------------

@app.get("/api/archive")
async def archive_catalog() -> dict[str, Any]:
    """归档总览：数据文件数、已归档段、常驻内存、写失败与全部旧片清单。"""
    return engine().archive_catalog()


class ArchiveFaultIn(BaseModel):
    enabled: bool


@app.post("/api/debug/archive-fault")
async def archive_fault_injection(body: ArchiveFaultIn) -> dict[str, Any]:
    """演练用：打开后归档组写入一律抛 OSError，模拟磁盘写失败；关闭即恢复写入。"""
    engine().archive.fault_injection = bool(body.enabled)
    if not body.enabled:
        # 恢复写入：解除退避，下一 tick 立即补归档
        engine()._archive_retry_at_mono = 0.0
    engine()._event("archive_fault_toggle", enabled=bool(body.enabled))
    return {"ok": True, "fault_injection": engine().archive.fault_injection}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("EDGE_PORT", "8000"))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port,
                log_level=os.getenv("UVICORN_LOG_LEVEL", "info"))
