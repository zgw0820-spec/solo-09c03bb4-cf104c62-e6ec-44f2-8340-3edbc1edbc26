"""M3U8 解析与边缘清单渲染（纯标准库）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin


@dataclass(frozen=True)
class SourceEntry:
    seq: int
    pdt: str | None          # 归一化后的 UTC ISO 字符串（秒级 Z）
    pdt_dt: datetime | None  # 用于节目时间对齐
    uri: str                 # 清单中的原始 URI
    url: str                 # 绝对地址


_PDT_RE = re.compile(r"^#EXT-X-PROGRAM-DATE-TIME:(.+)$", re.IGNORECASE)
_MEDIA_SEQ_RE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)", re.IGNORECASE)
_SEG_SEQ_RE = re.compile(r"seg[-/](\d+)\.ts", re.IGNORECASE)
_PDT_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%SZ",
)


def parse_pdt(value: str) -> datetime | None:
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+0000"
    # 兼容带冒号时区 +08:00
    if len(value) >= 5 and value[-3] == ":":
        value = value[:-3] + value[-2:]
    for fmt in _PDT_FORMATS:
        try:
            dt = datetime.strptime(value, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def format_pdt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_source_playlist(text: str, playlist_url: str) -> list[SourceEntry]:
    """解析源站清单。序号优先取分片文件名中的 ``seg-<seq>.ts``，
    取不到时用 MEDIA-SEQUENCE + 条目下标推算。"""
    entries: list[SourceEntry] = []
    media_sequence: int | None = None
    pending_pdt: datetime | None = None
    index = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_seq = _MEDIA_SEQ_RE.match(line)
        if m_seq:
            media_sequence = int(m_seq.group(1))
            continue
        m_pdt = _PDT_RE.match(line)
        if m_pdt:
            pending_pdt = parse_pdt(m_pdt.group(1))
            continue
        if line.startswith("#"):
            continue
        # 分片 URI 行
        uri = line
        m_seg = _SEG_SEQ_RE.search(uri)
        if m_seg:
            seq = int(m_seg.group(1))
        elif media_sequence is not None:
            seq = media_sequence + index
        else:
            seq = index
        entries.append(
            SourceEntry(
                seq=seq,
                pdt=format_pdt(pending_pdt),
                pdt_dt=pending_pdt,
                uri=uri,
                url=urljoin(playlist_url, uri),
            )
        )
        index += 1
        pending_pdt = None
    entries.sort(key=lambda e: e.seq)
    return entries


def render_edge_playlist(window: list) -> str:
    """渲染边缘 M3U8。

    ``window`` 为按边缘序号升序的 EdgeSegment 列表（最近三段）。
    - MEDIA-SEQUENCE 取窗口内最早一段的边缘序号，保证序号连续递增；
    - 切换后首段带 ``#EXT-X-DISCONTINUITY``；
    - 每段带节目时间 PDT 与固定的相对地址 ``seg/<edge_seq>.ts``。
    """
    if not window:
        return (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:2\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n"
        )
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:2",
        "#EXT-X-ALLOW-CACHE:YES",
        f"#EXT-X-MEDIA-SEQUENCE:{window[0].edge_seq}",
    ]
    for seg in window:
        if getattr(seg, "discontinuity", False):
            lines.append("#EXT-X-DISCONTINUITY")
        if seg.pdt:
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{seg.pdt}")
        lines.append("#EXTINF:2.000,")
        lines.append(f"seg/{seg.edge_seq}.ts")
    return "\n".join(lines) + "\n"
