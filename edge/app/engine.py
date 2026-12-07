"""边缘切流引擎。

核心不变量（对应值班需求）：
1. 边缘媒体序号 ``edge_seq`` 全局单调递增，每个序号只发布一次；
2. 已发布分片的 URL（``/edge/seg/<edge_seq>.ts``）与字节内容永久固定
   （ETag=sha256、immutable 缓存；未归档段内存+独立 TS，退窗后进归档容器）；
3. 边缘清单只暴露最近三段，但所有已发布分片在源站离线后仍可从边缘下载；
4. 切换采用“边界对齐”两阶段协议：
   - prepare：选定新源并做清单预检，旧源继续按 2 秒节奏出片；
   - commit：置位后，引擎在下一个分片边界（旧源下一段就绪时）尝试取新源
     同一节目时间网格槽位的分片；成功则以 edge_seq+1 发布并打
     EXT-X-DISCONTINUITY，切换 active；缺段/取片失败则记录原因并沿用旧路，
     旧源边界段照常发布；
5. 每个源累计回源分片字节数与分片数；
6. 退窗分片按边缘发布顺序每 group_size（默认 8）段共用一个归档数据文件：
   暂停出片时不足组先落盘、恢复后同名文件补齐；归档成功即释放常驻字节与
   独立 TS；写失败不影响供片，退避重试、恢复后补归档。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .archive import ArchiveStore, group_for_edge_seq
from .playlist import SourceEntry, parse_source_playlist, render_edge_playlist

log = logging.getLogger("edge.engine")

WINDOW_SIZE = 3
TICK_INTERVAL = 0.25
PREFLIGHT_INTERVAL = 1.0
CONTROL_REFRESH_INTERVAL = 1.0
MAX_EVENTS = 40
# 归档写失败后的重试间隔（秒）：失败段继续以内存/独立 TS 供片，恢复后补归档
ARCHIVE_RETRY_INTERVAL = 2.0
ARCHIVE_RETRY_JITTER = 0.5


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def human_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} GB"


@dataclass
class EdgeSegment:
    edge_seq: int
    source_id: str
    source_seq: int
    pdt: str
    size: int
    sha256: str
    discontinuity: bool
    published_at: str
    archived: bool = False
    archive_group: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_seq": self.edge_seq,
            "source_id": self.source_id,
            "source_seq": self.source_seq,
            "pdt": self.pdt,
            "size": self.size,
            "size_human": human_bytes(self.size),
            "sha256": self.sha256,
            "discontinuity": self.discontinuity,
            "archived": self.archived,
            "archive_group": self.archive_group,
            "url": f"/edge/seg/{self.edge_seq}.ts",
            "download_url": f"/edge/download/{self.edge_seq}",
            "published_at": self.published_at,
        }


@dataclass
class SourceRuntime:
    sid: str
    label: str
    base_url: str
    bytes_fetched: int = 0          # 回源分片字节数（只统计 .ts 分片体）
    segments_fetched: int = 0
    playlist_checks: int = 0
    playlist_errors: int = 0
    last_ok_at: str | None = None
    last_fetch_at: str | None = None
    last_error: str | None = None
    control: dict[str, Any] | None = None
    control_updated_at: float = 0.0


class SwitchConflict(RuntimeError):
    """切换状态机冲突（如未 prepare 就 commit）。"""


class EdgeEngine:
    def __init__(self, sources: dict[str, dict[str, str]], data_dir: Path) -> None:
        self.sources: dict[str, dict[str, str]] = sources
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 归档：每 group_size 个已退窗段共用一个数据文件
        self.group_size = int(os.getenv("ARCHIVE_GROUP_SIZE", "8"))
        archive_dir = Path(os.getenv("EDGE_ARCHIVE_DIR", str(self.data_dir / "archive")))
        self.archive = ArchiveStore(archive_dir)
        # 归档写失败/重试状态
        self.archive_last_error: dict[str, Any] | None = None
        self.archive_write_failures: int = 0
        self._archive_retry_at_mono: float = 0.0
        # 归档统计
        self.archived_count: int = 0
        self.archived_bytes: int = 0
        self.loose_bytes_freed: int = 0

        timeout = httpx.Timeout(connect=2.0, read=6.0, write=2.0, pool=2.0)
        self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)

        self.runtimes: dict[str, SourceRuntime] = {
            sid: SourceRuntime(sid=sid, label=cfg.get("label", sid), base_url=cfg["base_url"].rstrip("/"))
            for sid, cfg in sources.items()
        }

        # 已发布分片元数据：edge_seq -> 记录（永久保留，体积很小）
        self.segments: dict[int, EdgeSegment] = {}
        # 未归档分片的常驻媒体字节（归档成功后从这里释放）
        self.blob: dict[int, bytes] = {}
        self.next_edge_seq = 1

        # 每路源已发布到边缘的最后源序号
        self.cursors: dict[str, int | None] = {sid: None for sid in sources}

        # 切换状态机
        initial = os.getenv("INITIAL_SOURCE", "a").strip().lower()
        self.active: str = initial if initial in sources else next(iter(sources))
        self.phase: str = "serving"          # serving | preparing
        self.pending: str | None = None
        self.commit_armed: bool = False
        self.switch_error: dict[str, Any] | None = None
        self.events: list[dict[str, Any]] = []
        self.prepare_info: dict[str, dict[str, Any]] = {
            sid: {"checked_at": None, "ok": False, "error": None,
                  "count": 0, "latest_seq": None, "latest_pdt": None, "window": []}
            for sid in sources
        }

        self._last_preflight_mono: dict[str, float] = {sid: 0.0 for sid in sources}
        self._last_control_refresh_mono = 0.0
        self._task: asyncio.Task | None = None

        # 从持久化卷恢复历史归档（边缘重启后旧片仍可按原链接下载）
        self._recover_archived_segments()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._task = asyncio.create_task(self._run_loop(), name="edge-tick")
        self._event("engine_start", active=self.active, sources=list(self.sources))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self.client.aclose()

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("edge tick 异常: %s", exc)
                self._event("tick_error", detail=f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(TICK_INTERVAL)

    # ------------------------------------------------------------------ events
    def _event(self, kind: str, **detail: Any) -> dict[str, Any]:
        ev = {"at": now_iso(), "kind": kind, **detail}
        self.events.append(ev)
        if len(self.events) > MAX_EVENTS:
            self.events = self.events[-MAX_EVENTS:]
        log.info("edge event %s %s", kind, detail)
        return ev

    # ------------------------------------------------------------------ HTTP 回源
    def _playlist_url(self, sid: str) -> str:
        return f"{self.runtimes[sid].base_url}/hls/live.m3u8"

    async def fetch_playlist(self, sid: str) -> list[SourceEntry]:
        rt = self.runtimes[sid]
        url = self._playlist_url(sid)
        rt.playlist_checks += 1
        resp = await self.client.get(url)
        resp.raise_for_status()
        entries = parse_source_playlist(resp.text, url)
        rt.last_ok_at = now_iso()
        rt.last_error = None
        return entries

    async def fetch_segment_bytes(self, sid: str, entry: SourceEntry) -> bytes:
        rt = self.runtimes[sid]
        resp = await self.client.get(entry.url)
        resp.raise_for_status()
        data = resp.content
        rt.bytes_fetched += len(data)
        rt.segments_fetched += 1
        rt.last_fetch_at = now_iso()
        rt.last_error = None
        return data

    async def control_call(self, sid: str, action: str, payload: dict[str, Any]) -> tuple[int, Any]:
        rt = self.runtimes[sid]
        url = f"{rt.base_url}/control/{action}"
        resp = await self.client.post(url, json=payload)
        try:
            body = resp.json()
        except Exception:
            body = {"ok": False, "raw": resp.text[:500]}
        return resp.status_code, body

    async def fetch_source_playlist_text(self, sid: str) -> tuple[int, str]:
        resp = await self.client.get(self._playlist_url(sid))
        return resp.status_code, resp.text

    async def refresh_controls(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_control_refresh_mono < CONTROL_REFRESH_INTERVAL:
            return
        self._last_control_refresh_mono = now
        for sid, rt in self.runtimes.items():
            try:
                resp = await self.client.get(f"{rt.base_url}/control/state")
                resp.raise_for_status()
                rt.control = resp.json()
                rt.control_updated_at = now
            except Exception as exc:  # noqa: BLE001
                rt.control = None
                rt.last_error = f"控制面不可达: {type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------ 切换 API
    async def prepare_switch(self, target: str) -> dict[str, Any]:
        target = target.strip().lower()
        if target not in self.sources:
            raise KeyError(target)
        if self.phase == "preparing":
            raise SwitchConflict(f"已有进行中的准备切换（目标 {self.pending}），请先确认或取消")
        if target == self.active:
            raise SwitchConflict("目标源与当前在播源相同，无需切换")
        self.phase = "preparing"
        self.pending = target
        self.commit_armed = False
        self.switch_error = None
        self._event("switch_prepare", target=target, from_source=self.active)
        await self.refresh_controls(force=True)
        await self.preflight(target, force=True)
        return self.state()

    async def commit_switch(self) -> dict[str, Any]:
        if self.phase != "preparing" or not self.pending:
            raise SwitchConflict("当前没有已准备的切换，无法生效")
        self.commit_armed = True
        self._event("switch_commit_armed", target=self.pending, from_source=self.active,
                    note="等待下一个 2 秒分片边界")
        return {"armed": True, "phase": self.phase, "pending": self.pending,
                "message": "切换已排队：将在下一个分片边界对齐新源同节目时间槽位"}

    async def cancel_switch(self) -> dict[str, Any]:
        if self.phase != "preparing":
            raise SwitchConflict("当前没有准备中的切换")
        target = self.pending
        self.phase = "serving"
        self.pending = None
        self.commit_armed = False
        self._event("switch_cancel", target=target, active=self.active)
        return self.state()

    async def preflight(self, sid: str, force: bool = False) -> dict[str, Any]:
        info = self.prepare_info[sid]
        now_mono = time.monotonic()
        if not force and now_mono - self._last_preflight_mono[sid] < PREFLIGHT_INTERVAL:
            return info
        self._last_preflight_mono[sid] = now_mono
        info["checked_at"] = now_iso()
        try:
            entries = await self.fetch_playlist(sid)
            info.update(
                ok=True, error=None, count=len(entries),
                latest_seq=entries[-1].seq if entries else None,
                latest_pdt=entries[-1].pdt if entries else None,
                window=[{"seq": e.seq, "pdt": e.pdt} for e in entries[-6:]],
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            info.update(ok=False, error=msg)
            self.runtimes[sid].last_error = f"预检失败: {msg}"
        return info

    # ------------------------------------------------------------------ 主 tick
    async def tick(self) -> None:
        await self.refresh_controls()
        if self.phase == "preparing" and self.pending:
            await self.preflight(self.pending)
        await self._ingest_active()
        await self._archive_maintenance()

    async def _ingest_active(self) -> None:
        sid = self.active
        rt = self.runtimes[sid]
        try:
            entries = await self.fetch_playlist(sid)
        except Exception as exc:  # noqa: BLE001
            rt.last_error = f"获取清单失败: {type(exc).__name__}: {exc}"
            return  # 下一拍重试；已发布分片不受影响

        if not entries:
            return

        cursor = self.cursors[sid]
        if cursor is None:
            # 边缘启动：先取源清单最新一段建立游标，避免瞬间补发整窗
            nxt = entries[-1]
        else:
            nxt = next((e for e in entries if e.seq == cursor + 1), None)
            if nxt is None:
                later = [e for e in entries if e.seq > cursor]
                if later:
                    nxt = later[0]  # 缺口恢复：取最早的未取段
                else:
                    return  # 旧路暂无新段（出片暂停/延迟/网格未到）

        # 切换边界钩子：在发布旧源边界段之前，先尝试新源同槽位
        if self.commit_armed and self.phase == "preparing" and self.pending:
            switched = await self._attempt_boundary_switch(self.pending, boundary=nxt)
            if switched:
                return
            # 切换失败已记录原因并回到 serving；继续照常发布旧路边界段

        try:
            data = await self.fetch_segment_bytes(sid, nxt)
        except Exception as exc:  # noqa: BLE001
            rt.last_error = f"取片失败 seq={nxt.seq}: {type(exc).__name__}: {exc}"
            self._event("segment_fetch_failed", source=sid, source_seq=nxt.seq,
                        error=f"{type(exc).__name__}: {exc}")
            return  # 游标不前进，下拍重试同一段

        seg = self._publish(sid, nxt, data, discontinuity=False)
        self.cursors[sid] = nxt.seq
        log.debug("边缘发布 edge_seq=%s src=%s seq=%s bytes=%s",
                  seg.edge_seq, sid, nxt.seq, seg.size)

    async def _wait_candidate(self, target: str, want_pdt_dt: datetime | None,
                             want_pdt_text: str, deadline_mono: float
                             ) -> tuple[SourceEntry | None, str | None]:
        """在边界处短等目标源生成同节目时间槽位。

        两路源在同一网格边界几乎同时渲染（ffmpeg 约数百毫秒），给一个有限宽限
        避免把正常的渲染竞态误判为缺段；超时仍缺则返回 (None, 原因)。
        """
        last_error: str | None = None
        while time.monotonic() < deadline_mono:
            try:
                entries = await self.fetch_playlist(target)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.25)
                continue
            cand = next((e for e in entries if e.pdt_dt is not None
                         and want_pdt_dt is not None and e.pdt_dt == want_pdt_dt), None)
            if cand is not None:
                return cand, None
            last_error = None
            await asyncio.sleep(0.25)
        return None, last_error

    async def _attempt_boundary_switch(self, target: str, boundary: SourceEntry) -> bool:
        """在边界处尝试切换。成功返回 True；任何失败都沿用旧路并记录原因。"""
        self.commit_armed = False  # 一次性尝试
        grace = float(os.getenv("SWITCH_BOUNDARY_GRACE", "1.8"))
        deadline = time.monotonic() + grace

        cand, playlist_error = await self._wait_candidate(
            target, boundary.pdt_dt, boundary.pdt or f"seq={boundary.seq}", deadline
        )
        if cand is None and playlist_error is not None:
            self._switch_failed(
                target, "source_unreachable",
                f"无法获取新源 {target.upper()} 的 M3U8（宽限 {grace:.1f}s 内持续失败）：{playlist_error}",
            )
            return False
        if cand is None:
            # 最后再取一次清单用于原因展示
            available: list[str] = []
            try:
                entries = await self.fetch_playlist(target)
                available = [e.pdt for e in entries[-4:] if e.pdt]
            except Exception:  # noqa: BLE001
                pass
            want = boundary.pdt or f"seq={boundary.seq}"
            self._switch_failed(
                target, "missing_segment",
                f"新源 {target.upper()} 缺少紧接边界的节目整段（需要节目时间 {want}，"
                f"对应旧源序号 {boundary.seq}；已等待 {grace:.1f}s）；"
                f"新源清单近期节目时间：{', '.join(available) or '无'}。"
                f"可能原因：新源暂停出片、延迟过大或链路中断。",
            )
            return False

        try:
            data = await self.fetch_segment_bytes(target, cand)
        except Exception as exc:  # noqa: BLE001
            self._switch_failed(
                target, "fetch_failed",
                f"新源 {target.upper()} 分片取片失败（源序号 {cand.seq}，节目时间 {cand.pdt}）："
                f"{type(exc).__name__}: {exc}",
            )
            return False

        seg = self._publish(target, cand, data, discontinuity=True)
        old = self.active
        self.active = target
        self.cursors[target] = cand.seq
        self.phase = "serving"
        self.pending = None
        self.switch_error = None
        self._event(
            "switch_success",
            **{"from": old, "to": target, "edge_seq": seg.edge_seq,
               "source_seq": cand.seq, "pdt": cand.pdt, "size": seg.size,
               "sha256": seg.sha256[:16], "discontinuity": True},
        )
        log.info("切换生效 %s -> %s edge_seq=%s pdt=%s", old, target, seg.edge_seq, cand.pdt)
        return True

    def _switch_failed(self, target: str, reason: str, detail: str) -> None:
        self.phase = "serving"
        self.pending = None
        self.commit_armed = False
        self.switch_error = {"at": now_iso(), "target": target, "reason": reason, "detail": detail}
        self._event("switch_failed", target=target, reason=reason, detail=detail,
                    active_kept=self.active)
        log.warning("切换失败，沿用旧路 %s：[%s] %s", self.active, reason, detail)

    # ------------------------------------------------------------------ 发布/存储
    def _publish(self, sid: str, entry: SourceEntry, data: bytes,
                 discontinuity: bool) -> EdgeSegment:
        edge_seq = self.next_edge_seq
        self.next_edge_seq += 1
        seg = EdgeSegment(
            edge_seq=edge_seq,
            source_id=sid,
            source_seq=entry.seq,
            pdt=entry.pdt or "",
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            discontinuity=discontinuity,
            published_at=now_iso(),
        )
        self.segments[edge_seq] = seg
        self.blob[edge_seq] = data
        # 落盘固定内容（容器中为持久化卷；原生运行为 .data 目录）。
        # 该独立 TS 文件在分片退窗并归档成功后删除。
        try:
            (self.data_dir / f"{edge_seq:06d}.ts").write_bytes(data)
        except Exception as exc:  # noqa: BLE001
            log.warning("边缘分片落盘失败 edge_seq=%s: %s", edge_seq, exc)
        return seg

    def window(self, limit: int = WINDOW_SIZE) -> list[EdgeSegment]:
        seqs = sorted(self.segments)
        return [self.segments[s] for s in seqs[-limit:]]

    def playlist_text(self) -> str:
        return render_edge_playlist(self.window())

    # ------------------------------------------------------------------ 归档
    def _eligible_for_archive(self) -> set[int]:
        """已退窗（不在最近三段直播窗口内）且尚未归档的边缘序号。"""
        window_seqs = {s.edge_seq for s in self.window()}
        return {
            seq for seq in self.segments
            if seq not in window_seqs and not self.segments[seq].archived
        }

    def _active_source_paused(self) -> bool:
        control = self.runtimes[self.active].control
        return bool(control and control.get("producing") is False)

    async def _archive_maintenance(self) -> None:
        """归档调度（每 tick 调用）：

        - 整组（group_size 段、全部已退窗）立即归档；
        - 暂停出片时把未满的一组也落盘；恢复出片、新段退窗后整体重写补齐；
        - 写失败不清理原字节/独立 TS，按退避重试，恢复后补归档。
        """
        now_mono = time.monotonic()
        if now_mono < self._archive_retry_at_mono:
            return

        eligible = self._eligible_for_archive()
        if not eligible:
            return

        groups: dict[int, list[int]] = {}
        for seq in eligible:
            grp = group_for_edge_seq(seq, self.group_size)
            groups.setdefault(grp, []).append(seq)

        paused = self._active_source_paused()
        # 暂停期落盘的不足组（组内已有归档段但未满）：恢复出片后，只要同组
        # 又有新的退窗候选，就用完整成员列表整体重写、补齐到同一组文件。
        archived_per_group: dict[int, int] = {}
        for seg in self.segments.values():
            if seg.archived and seg.archive_group is not None:
                archived_per_group[seg.archive_group] = \
                    archived_per_group.get(seg.archive_group, 0) + 1
        partial_groups = {
            grp for grp, count in archived_per_group.items() if count < self.group_size
        }
        for grp, seqs in sorted(groups.items()):
            seqs.sort()
            full = len(seqs) >= self.group_size
            if not full and not paused and grp not in partial_groups:
                continue  # 未满组且未暂停：继续等待同组新段退窗
            await self._flush_group(grp, seqs)
            if self.archive_last_error:
                break  # 写盘失败：退避后整体重试，先前已归档组不受影响

    def _group_members(self, group: int) -> list[tuple[EdgeSegment, bytes]]:
        """收集一组的完整成员（含此前已归档、需随补齐一起重写的段）。"""
        start = group * self.group_size + 1
        end = start + self.group_size
        members: list[tuple[EdgeSegment, bytes]] = []
        for seq in range(start, end):
            seg = self.segments.get(seq)
            if seg is None:
                continue
            if seq in self.blob:
                members.append((seg, self.blob[seq]))
            elif seg.archived:
                # 暂停期已落盘的不足组：补齐重写时从归档取回该段字节
                data, _ = self.archive.read_segment(group, seq)
                members.append((seg, data))
            else:
                path = self.data_dir / f"{seq:06d}.ts"
                members.append((seg, path.read_bytes()))
        return members

    async def _flush_group(self, group: int, eligible_seqs: list[int]) -> None:
        try:
            members = await asyncio.to_thread(self._group_members, group)
            members.sort(key=lambda item: item[0].edge_seq)
            await asyncio.to_thread(self.archive.write_group, group, members)
        except Exception as exc:  # noqa: BLE001
            self.archive_write_failures += 1
            self.archive_last_error = {
                "at": now_iso(),
                "group": group,
                "segments": eligible_seqs,
                "error": f"{type(exc).__name__}: {exc}",
            }
            backoff = ARCHIVE_RETRY_INTERVAL + random.random() * ARCHIVE_RETRY_JITTER
            self._archive_retry_at_mono = time.monotonic() + backoff
            self._event("archive_write_failed", group=group,
                        segments=eligible_seqs, error=self.archive_last_error["error"],
                        retry_in_seconds=round(backoff, 2))
            log.warning("归档组 %s 写失败，原字节继续供片，%.1fs 后重试: %s",
                        group, backoff, exc)
            return

        # 写盘成功：释放常驻媒体字节并删除独立 TS 文件
        freed_files = 0
        freed_bytes = 0
        flushed_seqs: list[int] = []
        for seg, data in members:
            if seg.archived:
                continue  # 补齐重写：此前已释放过
            seg.archived = True
            seg.archive_group = group
            self.blob.pop(seg.edge_seq, None)
            loose = self.data_dir / f"{seg.edge_seq:06d}.ts"
            try:
                loose.unlink()
                freed_files += 1
                freed_bytes += len(data)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("独立 TS 删除失败 edge_seq=%s: %s", seg.edge_seq, exc)
            self.archived_count += 1
            self.archived_bytes += len(data)
            flushed_seqs.append(seg.edge_seq)
        self.loose_bytes_freed += freed_bytes

        was_error = self.archive_last_error is not None
        self.archive_last_error = None
        self._archive_retry_at_mono = 0.0
        self._event(
            "archive_flush",
            group=group,
            file=self.archive.path_for(group).name,
            segments=flushed_seqs,
            partial=len(members) < self.group_size,
            resumed_after_failure=was_error,
            freed_files=freed_files,
            freed_bytes=freed_bytes,
        )
        log.info("归档组 %s 完成：段=%s 部分组=%s 释放独立TS=%s (%s B)",
                 group, flushed_seqs, len(members) < self.group_size,
                 freed_files, freed_bytes)

    def _recover_archived_segments(self) -> None:
        """启动时扫描归档目录与落盘目录，重建分片元数据（重启后旧片链接仍可用）。"""
        records = self.archive.scan_existing()
        recovered = 0
        for edge_seq, rec in sorted(records.items()):
            if edge_seq in self.segments:
                continue
            self.segments[edge_seq] = EdgeSegment(
                edge_seq=edge_seq,
                source_id=rec.source_id,
                source_seq=rec.source_seq,
                pdt=rec.pdt,
                size=rec.length,
                sha256=rec.sha256,
                discontinuity=rec.discontinuity,
                published_at=rec.published_at,
                archived=True,
                archive_group=group_for_edge_seq(edge_seq, self.group_size),
            )
            self.archived_count += 1
            self.archived_bytes += rec.length
            recovered += 1
        # 归档前崩溃残留的独立 TS（已落盘但未进归档）：登记为未归档，
        # 由后续归档调度在退窗后统一归档。
        for path in sorted(self.data_dir.glob("*.ts")):
            try:
                edge_seq = int(path.stem)
            except ValueError:
                continue
            if edge_seq in self.segments:
                continue
            data = path.read_bytes()
            self.segments[edge_seq] = EdgeSegment(
                edge_seq=edge_seq,
                source_id="",
                source_seq=0,
                pdt="",
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                discontinuity=False,
                published_at="",
            )
            self.blob[edge_seq] = data
            log.info("恢复未归档独立 TS edge_seq=%s（%s B）", edge_seq, len(data))
        if recovered:
            self.next_edge_seq = max(self.next_edge_seq, max(self.segments) + 1)
            self._event("archive_recovered", segments=recovered,
                        total_known=len(self.segments))
            log.info("启动恢复归档分片 %s 个，已知分片共 %s 个", recovered, len(self.segments))

    def get_segment(self, edge_seq: int) -> tuple[EdgeSegment, bytes, str] | None:
        """取分片，返回 (元数据, 字节, 存储位置)。

        存储位置：``memory``（未归档常驻内存）、``loose``（独立 TS 落盘文件）、
        ``archive:<file>``（归档组文件，单段定长读取）。
        """
        seg = self.segments.get(edge_seq)
        if seg is None:
            return None
        data = self.blob.get(edge_seq)
        if data is not None:
            return seg, data, "memory"
        if seg.archived and seg.archive_group is not None:
            try:
                data, rec = self.archive.read_segment(seg.archive_group, edge_seq)
                return seg, data, f"archive:{self.archive.path_for(seg.archive_group).name}"
            except (KeyError, OSError) as exc:
                log.error("归档读取失败 edge_seq=%s group=%s: %s",
                          edge_seq, seg.archive_group, exc)
                return None
        # 未归档但内存已释放（如启动恢复的残留 TS）：读独立文件
        path = self.data_dir / f"{edge_seq:06d}.ts"
        if path.exists():
            data = path.read_bytes()
            return seg, data, "loose"
        return None

    def archive_catalog(self) -> dict[str, Any]:
        files = self.archive.list_files()
        archived_segments = [
            self.segments[seq].to_dict()
            for seq in sorted(self.segments)
            if self.segments[seq].archived
        ]
        return {
            "group_size": self.group_size,
            "archive_dir": str(self.archive.archive_dir),
            "data_files": files,
            "data_file_count": len(files),
            "archived_segments": archived_segments,
            "archived_count": self.archived_count,
            "archived_bytes": self.archived_bytes,
            "archived_bytes_human": human_bytes(self.archived_bytes),
            "resident_segments": len(self.blob),
            "resident_bytes": sum(len(b) for b in self.blob.values()),
            "resident_bytes_human": human_bytes(sum(len(b) for b in self.blob.values())),
            "loose_bytes_freed": self.loose_bytes_freed,
            "write_failures": self.archive_write_failures,
            "fault_injection": self.archive.fault_injection,
            "last_error": self.archive_last_error,
        }

    # ------------------------------------------------------------------ 状态快照
    def state(self) -> dict[str, Any]:
        win = [s.to_dict() for s in self.window()]
        newest = self.segments[max(self.segments)] if self.segments else None
        sources: dict[str, Any] = {}
        for sid, rt in self.runtimes.items():
            sources[sid] = {
                "id": sid,
                "label": rt.label,
                "base_url": rt.base_url,
                "stats": {
                    "bytes_fetched": rt.bytes_fetched,
                    "bytes_fetched_human": human_bytes(rt.bytes_fetched),
                    "segments_fetched": rt.segments_fetched,
                    "playlist_checks": rt.playlist_checks,
                    "playlist_errors": rt.playlist_errors,
                    "last_ok_at": rt.last_ok_at,
                    "last_fetch_at": rt.last_fetch_at,
                    "last_error": rt.last_error,
                },
                "control": rt.control,
                "control_age_seconds": round(time.monotonic() - rt.control_updated_at, 1)
                if rt.control_updated_at else None,
                "prepare": self.prepare_info[sid],
            }
        resident_bytes = sum(len(b) for b in self.blob.values())
        return {
            "server_time": now_iso(),
            "edge": {
                "active_source": self.active,
                "phase": self.phase,
                "pending_target": self.pending,
                "commit_armed": self.commit_armed,
                "next_edge_seq": self.next_edge_seq,
                "last_edge_seq": newest.edge_seq if newest else None,
                "last_pdt": newest.pdt if newest else None,
                "total_published": len(self.segments),
                "window_size": WINDOW_SIZE,
                "playlist_window": win,
                "switch_error": self.switch_error,
                "events": list(reversed(self.events[-15:])),
            },
            "archive": {
                "group_size": self.group_size,
                "data_file_count": len(self.archive.list_files()),
                "archived_count": self.archived_count,
                "archived_bytes": self.archived_bytes,
                "archived_bytes_human": human_bytes(self.archived_bytes),
                "resident_segments": len(self.blob),
                "resident_bytes": resident_bytes,
                "resident_bytes_human": human_bytes(resident_bytes),
                "write_failures": self.archive_write_failures,
                "fault_injection": self.archive.fault_injection,
                "last_error": self.archive_last_error,
            },
            "sources": sources,
        }
