"""边缘分片归档存储。

需求要点：
- 片段退窗（滑出最近三段直播清单）后进入归档；
- 按边缘发布顺序，每 ``ARCHIVE_GROUP_SIZE``（默认 8）个段共用一个数据文件；
- 暂停出片时允许把未满的一组先落盘，恢复出片后继续补齐同一组（原子重写）；
- 归档成功后由引擎释放常驻媒体字节与独立 TS 文件；
- 从归档取单段时，只 seek 到该段的偏移、只读该段长度的字节，不整文件回读。

归档文件格式（魔数 ``EDGEAR1``，多字节整数全部大端）::

    Header（32 字节，struct 格式 ">8sHIIQ6s"）
      magic       8B   b"EDGEAR1\\n"
      version     u16  当前为 1
      group       u32  组号（从 0 起；文件名用 group+1）
      count       u32  本组实际段数（暂停出片时允许 < 8）
      index_off   u64  索引区相对文件头的偏移
      reserved    6B
    Payload 区：按索引顺序首尾拼接的原始 TS 字节
    索引区：count 条定长记录（每条 160 字节，">IIQQ32s16s40s40sB7s"）
      edge_seq u32 / source_seq u32 / offset u64 / length u64 /
      sha256 32B / source_id 16B / pdt 40B / published_at 40B /
      discontinuity u8 / reserved 7B

定长记录让单段读取只需一次 seek + 一次定长 read；写入采用
``临时文件 + fsync + os.replace`` 原子替换，补齐重写期间读请求始终看到完整旧文件。
"""

from __future__ import annotations

import hashlib
import logging
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("edge.archive")

MAGIC = b"EDGEAR1\n"
VERSION = 1
HEADER_SIZE = 32
HEADER_STRUCT = struct.Struct(">8sHIIQ6s")
RECORD_SIZE = 160
RECORD_STRUCT = struct.Struct(">IIQQ32s16s40s40sB7s")

SOURCE_ID_WIDTH = 16
PDT_WIDTH = 40
PUBLISHED_AT_WIDTH = 40


def group_for_edge_seq(edge_seq: int, group_size: int) -> int:
    """边缘发布顺序分组：edge_seq 从 1 起连续，1..N 为第 0 组，依次类推。"""
    return (edge_seq - 1) // group_size


def archive_file_name(group: int) -> str:
    return f"archive-{group + 1:08d}.ear"


def _fix_text(value: str, width: int) -> bytes:
    raw = (value or "").encode("utf-8")[:width]
    return raw + b"\x00" * (width - len(raw))


def _unfix_text(raw: bytes) -> str:
    return raw.rstrip(b"\x00").decode("utf-8", errors="replace")


@dataclass(frozen=True)
class ArchiveRecord:
    edge_seq: int
    source_seq: int
    offset: int
    length: int
    sha256: str
    source_id: str
    pdt: str
    published_at: str
    discontinuity: bool


class ArchiveIntegrityError(RuntimeError):
    """归档数据校验失败（字节与索引 sha256 不一致）。"""


class ArchiveStore:
    """归档目录管理：组文件原子写、单段定长读、启动扫描恢复。"""

    def __init__(self, archive_dir: Path) -> None:
        self.archive_dir = Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        # 测试用故障注入：置 True 后所有写组操作抛 OSError，模拟磁盘写失败
        self.fault_injection: bool = False
        # group -> (mtime, records list)
        self._index_cache: dict[int, tuple[float, list[ArchiveRecord]]] = {}

    # ------------------------------------------------------------------ 路径
    def path_for(self, group: int) -> Path:
        return self.archive_dir / archive_file_name(group)

    def _tmp_path_for(self, group: int) -> Path:
        return self.archive_dir / f".{archive_file_name(group)}.tmp-{os.getpid()}"

    def _open(self, path: Path, mode: str):  # 便于测试包装计数
        return open(path, mode)

    # ------------------------------------------------------------------ 写
    def write_group(self, group: int, members: list[tuple]) -> Path:
        """把一整组（EdgeSegment, bytes）原子写入组数据文件。

        暂停期间的不足组与恢复后的补齐都走这里：成员列表始终是该组当前的
        完整集合，整体重写、原子改名，文件名（组号）保持不变。
        """
        if self.fault_injection:
            raise OSError("fault_injection: 模拟归档磁盘写入失败")
        if not members:
            raise ValueError("write_group 收到空成员列表")

        records: list[ArchiveRecord] = []
        payload = bytearray()
        offset = HEADER_SIZE
        for seg, data in members:
            digest = hashlib.sha256(data).digest()
            if digest.hex() != seg.sha256:
                # 理论上不应发生：内存字节与发布时记录的哈希不一致
                raise ArchiveIntegrityError(
                    f"edge_seq={seg.edge_seq} 归档前哈希校验失败"
                )
            records.append(
                ArchiveRecord(
                    edge_seq=seg.edge_seq,
                    source_seq=seg.source_seq,
                    offset=offset,
                    length=len(data),
                    sha256=seg.sha256,
                    source_id=seg.source_id,
                    pdt=seg.pdt,
                    published_at=seg.published_at,
                    discontinuity=bool(seg.discontinuity),
                )
            )
            payload.extend(data)
            offset += len(data)

        index_off = offset
        tmp = self._tmp_path_for(group)
        try:
            with self._open(tmp, "wb") as fh:
                fh.write(HEADER_STRUCT.pack(
                    MAGIC, VERSION, group, len(records), index_off, b"\x00" * 6
                ))
                fh.write(payload)
                for rec in records:
                    fh.write(RECORD_STRUCT.pack(
                        rec.edge_seq,
                        rec.source_seq,
                        rec.offset,
                        rec.length,
                        bytes.fromhex(rec.sha256),
                        _fix_text(rec.source_id, SOURCE_ID_WIDTH),
                        _fix_text(rec.pdt, PDT_WIDTH),
                        _fix_text(rec.published_at, PUBLISHED_AT_WIDTH),
                        1 if rec.discontinuity else 0,
                        b"\x00" * 7,
                    ))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path_for(group))
            # 目录项 fsync，确保崩溃后 rename 持久
            try:
                dir_fd = os.open(self.archive_dir, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        self._index_cache[group] = (self.path_for(group).stat().st_mtime, records)
        log.info("归档组 %s 写入完成：%s，段数=%s，字节=%s",
                 group, archive_file_name(group), len(records), len(payload))
        return self.path_for(group)

    # ------------------------------------------------------------------ 读
    def _load_index(self, group: int) -> list[ArchiveRecord]:
        path = self.path_for(group)
        mtime = path.stat().st_mtime
        cached = self._index_cache.get(group)
        if cached and cached[0] == mtime:
            return cached[1]
        with self._open(path, "rb") as fh:
            magic, version, grp, count, index_off, _ = HEADER_STRUCT.unpack(
                fh.read(HEADER_SIZE)
            )
            if magic != MAGIC:
                raise ArchiveIntegrityError(f"{path} 魔数不匹配: {magic!r}")
            if version != VERSION or grp != group:
                raise ArchiveIntegrityError(
                    f"{path} 头不匹配 version={version} group={grp} 期望 group={group}"
                )
            fh.seek(index_off)
            raw = fh.read(RECORD_SIZE * count)
            if len(raw) != RECORD_SIZE * count:
                raise ArchiveIntegrityError(f"{path} 索引区不完整")
        records: list[ArchiveRecord] = []
        for i in range(count):
            (edge_seq, source_seq, off, length, sha, src, pdt, pub,
             disc, _res) = RECORD_STRUCT.unpack(raw[i * RECORD_SIZE:(i + 1) * RECORD_SIZE])
            records.append(ArchiveRecord(
                edge_seq=edge_seq,
                source_seq=source_seq,
                offset=off,
                length=length,
                sha256=sha.hex(),
                source_id=_unfix_text(src),
                pdt=_unfix_text(pdt),
                published_at=_unfix_text(pub),
                discontinuity=bool(disc),
            ))
        self._index_cache[group] = (mtime, records)
        return records

    def read_segment(self, group: int, edge_seq: int) -> tuple[bytes, ArchiveRecord]:
        """只读取归档组中指定的一个段：一次 seek + 一次定长 read。"""
        records = self._load_index(group)
        rec = next((r for r in records if r.edge_seq == edge_seq), None)
        if rec is None:
            raise KeyError(f"归档组 {group} 中不存在 edge_seq={edge_seq}")
        with self._open(self.path_for(group), "rb") as fh:
            fh.seek(rec.offset)
            data = fh.read(rec.length)  # 只读该段字节，不触碰其它段
        if len(data) != rec.length:
            raise ArchiveIntegrityError(
                f"edge_seq={edge_seq} 归档读取长度不符: {len(data)} != {rec.length}"
            )
        if hashlib.sha256(data).hexdigest() != rec.sha256:
            raise ArchiveIntegrityError(f"edge_seq={edge_seq} 归档字节哈希校验失败")
        return data, rec

    # ------------------------------------------------------------------ 扫描
    def scan_existing(self) -> dict[int, ArchiveRecord]:
        """启动扫描：读全部组文件索引，恢复 edge_seq -> 记录映射。"""
        catalog: dict[int, ArchiveRecord] = {}
        for path in sorted(self.archive_dir.glob("archive-*.ear")):
            try:
                grp = int(path.name.removeprefix("archive-").removesuffix(".ear")) - 1
            except ValueError:
                log.warning("跳过无法解析的归档文件名: %s", path)
                continue
            try:
                for rec in self._load_index(grp):
                    catalog[rec.edge_seq] = rec
            except (OSError, ArchiveIntegrityError) as exc:
                log.warning("归档组 %s 索引加载失败: %s", grp, exc)
        return catalog

    def list_files(self) -> list[dict[str, int | str]]:
        out: list[dict[str, int | str]] = []
        for path in sorted(self.archive_dir.glob("archive-*.ear")):
            try:
                grp = int(path.name.removeprefix("archive-").removesuffix(".ear")) - 1
                records = self._load_index(grp)
                st = path.stat()
                seqs = [r.edge_seq for r in records]
                out.append({
                    "group": grp,
                    "file": path.name,
                    "segment_count": len(records),
                    "size_bytes": st.st_size,
                    "first_edge_seq": min(seqs),
                    "last_edge_seq": max(seqs),
                    "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)),
                })
            except (OSError, ValueError, ArchiveIntegrityError) as exc:
                log.warning("归档文件 %s 统计失败: %s", path, exc)
        return out
