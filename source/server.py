"""本地双源中的一个 HLS 源站（FastAPI）。

同一个镜像/代码通过环境变量 ``SOURCE_ID`` 区分 A/B 两路源。

职责：
- 按共享的 2 秒节目时间网格（``PROGRAM_BASE`` + seq*2s）持续出片；
- 提供源 M3U8 与固定内容的分片地址 ``/hls/seg/{seq}.ts``；
- 提供值班/测试用控制接口：出片开关、回源延迟、链路断线、重置。

控制接口供边缘页面同源代理调用，也可直接 curl 源站端口。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from media import SEGMENT_SECONDS, render_segment

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("origin")

SOURCE_ID = os.getenv("SOURCE_ID", "a").strip().lower()
SOURCE_LABEL = os.getenv(
    "SOURCE_LABEL",
    f"源站 {SOURCE_ID.upper()} · 本地双源",
)
PROGRAM_BASE_TEXT = os.getenv("PROGRAM_BASE", "2026-12-06T00:00:00Z")
MEDIA_BACKEND = os.getenv("MEDIA_BACKEND", "auto").strip().lower()  # auto|ffmpeg|ts
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
AUDIO_FREQ = int(os.getenv("AUDIO_FREQ", "440" if SOURCE_ID == "a" else "660"))
PLAYLIST_WINDOW = int(os.getenv("PLAYLIST_WINDOW", "8"))
LATENCY_MAX = float(os.getenv("LATENCY_MAX", "15"))

# 共享节目网格：两路源用同一个 PROGRAM_BASE，因此相同 seq 的节目时间完全一致。
PROGRAM_BASE = datetime.fromisoformat(
    PROGRAM_BASE_TEXT.replace("Z", "+00:00")
).astimezone(timezone.utc)
GRID_EPOCH = PROGRAM_BASE.timestamp()


def pdt_for_seq(seq: int) -> datetime:
    return PROGRAM_BASE + timedelta(seconds=seq * SEGMENT_SECONDS)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{dt.astimezone(timezone.utc).microsecond // 1000:03d}Z"


def pdt_tag(dt: datetime) -> str:
    # HLS EXT-X-PROGRAM-DATE-TIME 使用秒级 ISO8601（带 Z）即可
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class SegmentRecord:
    seq: int
    pdt: datetime
    data: bytes
    backend: str
    born_mono: float
    visible_at_mono: float


class OriginState:
    def __init__(self) -> None:
        self.segments: dict[int, SegmentRecord] = {}
        self.producing: bool = True
        self.latency: float = 0.0
        self.disconnected: bool = False
        self.last_generated_grid: int = self._current_grid() - 1
        self.total_bytes: int = 0
        self.render_failures: int = 0
        self.started_at: float = time.time()

    @staticmethod
    def _current_grid() -> int:
        return int((time.time() - GRID_EPOCH) // SEGMENT_SECONDS)

    def visible_segments(self) -> list[SegmentRecord]:
        now = time.monotonic()
        return [s for s in self.segments.values() if s.visible_at_mono <= now]

    def control_snapshot(self) -> dict[str, Any]:
        vis = self.visible_segments()
        latest = vis[-1] if vis else None
        return {
            "source_id": SOURCE_ID,
            "label": SOURCE_LABEL,
            "producing": self.producing,
            "latency_seconds": round(self.latency, 2),
            "disconnected": self.disconnected,
            "media_backend": MEDIA_BACKEND,
            "audio_freq": AUDIO_FREQ,
            "program_base": PROGRAM_BASE_TEXT,
            "grid_seconds": SEGMENT_SECONDS,
            "next_grid_seq": self._current_grid(),
            "segment_count_total": len(self.segments),
            "segment_count_visible": len(vis),
            "bytes_total": self.total_bytes,
            "render_failures": self.render_failures,
            "latest_seq": latest.seq if latest else None,
            "latest_pdt": pdt_tag(latest.pdt) if latest else None,
            "uptime_seconds": round(time.time() - self.started_at, 1),
        }

    def reset(self) -> None:
        self.segments.clear()
        self.producing = True
        self.latency = 0.0
        self.disconnected = False
        self.render_failures = 0
        self.total_bytes = 0
        self.last_generated_grid = self._current_grid() - 1
        log.info("源站 %s 状态已重置", SOURCE_ID)


state = OriginState()
app = FastAPI(title=f"HLS Origin {SOURCE_ID.upper()}", version="1.0.0")


# ---------------------------------------------------------------------------
# 生产循环：按 2 秒节目网格出片
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def _start_producer() -> None:
    import asyncio

    async def producer() -> None:
        log.info("源站 %s 生产循环启动 backend=%s ffmpeg=%s", SOURCE_ID, MEDIA_BACKEND, FFMPEG_BIN)
        while True:
            await asyncio.sleep(0.2)
            if not state.producing:
                continue
            grid = state._current_grid()
            if grid <= state.last_generated_grid:
                continue
            # 每次 tick 最多补一个网格段；若渲染耗时跨边界，下一轮继续追赶。
            seq = grid
            pdt = pdt_for_seq(seq)
            try:
                result = await render_segment(
                    MEDIA_BACKEND, FFMPEG_BIN, SOURCE_ID, seq, AUDIO_FREQ
                )
            except Exception as exc:  # noqa: BLE001
                state.render_failures += 1
                log.exception("源站 %s seq=%s 渲染失败: %s", SOURCE_ID, seq, exc)
                state.last_generated_grid = grid  # 避免同一格反复重试刷屏
                continue
            now_mono = time.monotonic()
            rec = SegmentRecord(
                seq=seq,
                pdt=pdt,
                data=result.data,
                backend=result.backend,
                born_mono=now_mono,
                visible_at_mono=now_mono + max(0.0, state.latency),
            )
            state.segments[seq] = rec
            state.total_bytes += len(rec.data)
            state.last_generated_grid = grid
            log.info(
                "源站 %s 出片 seq=%s pdt=%s bytes=%s backend=%s latency=%.1fs",
                SOURCE_ID, seq, pdt_tag(pdt), len(rec.data), result.backend, state.latency,
            )

    asyncio.create_task(producer())


# ---------------------------------------------------------------------------
# 断线模拟中间件：HLS 数据面在断线时直接返回 503（控制面与健康检查保留）
# ---------------------------------------------------------------------------

@app.middleware("http")
async def disconnect_guard(request: Request, call_next):
    if state.disconnected and request.url.path.startswith("/hls/"):
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "error": "source_link_disconnected",
                "source_id": SOURCE_ID,
                "detail": f"源站 {SOURCE_ID.upper()} 链路已断开（断线模拟），HLS 数据面不可用",
            },
        )
    return await call_next(request)


# ---------------------------------------------------------------------------
# 控制接口
# ---------------------------------------------------------------------------

class ProduceIn(BaseModel):
    enabled: bool


class LatencyIn(BaseModel):
    seconds: float


class DisconnectIn(BaseModel):
    disconnected: bool


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "source_id": SOURCE_ID, "disconnected": state.disconnected}


@app.get("/control/state")
async def control_state() -> dict[str, Any]:
    return state.control_snapshot()


@app.post("/control/produce")
async def set_produce(body: ProduceIn) -> dict[str, Any]:
    state.producing = body.enabled
    log.info("源站 %s 出片开关 -> %s", SOURCE_ID, state.producing)
    return {"ok": True, **state.control_snapshot()}


@app.post("/control/latency")
async def set_latency(body: LatencyIn) -> dict[str, Any]:
    state.latency = min(LATENCY_MAX, max(0.0, float(body.seconds)))
    log.info("源站 %s 延迟 -> %.2fs", SOURCE_ID, state.latency)
    return {"ok": True, **state.control_snapshot()}


@app.post("/control/disconnect")
async def set_disconnect(body: DisconnectIn) -> dict[str, Any]:
    state.disconnected = body.disconnected
    log.warning("源站 %s 断线模拟 -> %s", SOURCE_ID, state.disconnected)
    return {"ok": True, **state.control_snapshot()}


@app.post("/control/reset")
async def reset() -> dict[str, Any]:
    state.reset()
    return {"ok": True, **state.control_snapshot()}


# ---------------------------------------------------------------------------
# HLS 数据面
# ---------------------------------------------------------------------------

def render_source_playlist() -> str:
    visible = state.visible_segments()
    window = visible[-PLAYLIST_WINDOW:]
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{SEGMENT_SECONDS}",
        "#EXT-X-ALLOW-CACHE:YES",
        f"#EXT-X-MEDIA-SEQUENCE:{window[0].seq if window else state._current_grid()}",
    ]
    for seg in window:
        lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{pdt_tag(seg.pdt)}")
        lines.append(f"#EXTINF:{SEGMENT_SECONDS:.3f},")
        lines.append(f"seg/{seg.seq}.ts")  # 与路由 /hls/seg/{{seq}}.ts 一致
    return "\n".join(lines) + "\n"


@app.get("/hls/live.m3u8")
@app.get("/hls/playlist.m3u8")
async def live_playlist() -> PlainTextResponse:
    return PlainTextResponse(
        render_source_playlist(),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/hls/seg/{seq}.ts")
async def get_segment(seq: int) -> Response:
    rec = state.segments.get(seq)
    if rec is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "segment_not_found", "seq": seq})
    if time.monotonic() < rec.visible_at_mono:
        # 延迟尚未到期：对边缘表现为“新源缺段”
        return JSONResponse(status_code=404, content={"ok": False, "error": "segment_not_yet_visible", "seq": seq})
    return Response(
        content=rec.data,
        media_type="video/mp2t",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Source-Id": SOURCE_ID,
            "X-Source-Seq": str(rec.seq),
            "X-Program-Time": pdt_tag(rec.pdt),
            "X-Segment-Backend": rec.backend,
        },
    )


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": "hls-origin",
        "source_id": SOURCE_ID,
        "label": SOURCE_LABEL,
        "playlist": "/hls/live.m3u8",
        "control": "/control/state",
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, log_level=os.getenv("UVICORN_LOG_LEVEL", "info"))
