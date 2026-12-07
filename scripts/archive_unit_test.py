#!/usr/bin/env python3
"""归档存储单元测试（不起服务，纯本地文件格式验证）。

覆盖：
- 8 段一组的组合数据文件写入与单段定长读取；
- 从归档取单段只 read 该段长度的字节（包装 open 计数，不整文件回读）；
- 暂停出片：不足组先落盘；恢复后用同一文件名整体重写补齐到 8 段；
- 写失败故障注入抛 OSError，且不产生半文件；
- 启动扫描 scan_existing 恢复全量索引；
- 字节损坏时哈希校验抛 ArchiveIntegrityError。
"""

from __future__ import annotations

import hashlib
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "edge"))

from app.archive import (  # noqa: E402
    HEADER_SIZE,
    ArchiveIntegrityError,
    ArchiveStore,
    archive_file_name,
    group_for_edge_seq,
)
from app.engine import EdgeSegment  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""), flush=True)
    return bool(ok)


def make_seg(seq: int, size: int = 1880) -> tuple[EdgeSegment, bytes]:
    data = bytes(((seq * 7 + i) % 256 for i in range(size)))
    return EdgeSegment(
        edge_seq=seq, source_id="a", source_seq=9000 + seq, pdt=f"2026-12-06T00:00:{seq:02d}Z",
        size=len(data), sha256=hashlib.sha256(data).hexdigest(),
        discontinuity=(seq == 5), published_at="2026-12-06T01:00:00Z",
    ), data


class CountingStore(ArchiveStore):
    """统计 read 调用总字节，验证单段读取不触碰其它段。"""

    def __init__(self, archive_dir: pathlib.Path) -> None:
        super().__init__(archive_dir)
        self.bytes_read = 0
        self.read_calls = 0
        self.seek_offsets: list[int] = []

    def _open(self, path: pathlib.Path, mode: str):
        real = open(path, mode)
        if "r" in mode:
            orig_read = real.read
            orig_seek = real.seek

            def read_count(n=-1):
                chunk = orig_read(n)
                self.bytes_read += len(chunk)
                self.read_calls += 1
                return chunk

            def seek_count(pos, *args):
                self.seek_offsets.append(pos)
                return orig_seek(pos, *args)

            real.read = read_count  # type: ignore[method-assign]
            real.seek = seek_count  # type: ignore[method-assign]
        return real


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        store = CountingStore(root)

        # 1. 分组规则 ----------------------------------------------------
        check("分组：1..8 为第 0 组，9..16 为第 1 组",
              group_for_edge_seq(1, 8) == 0 and group_for_edge_seq(8, 8) == 0
              and group_for_edge_seq(9, 8) == 1 and group_for_edge_seq(16, 8) == 1)

        members = [make_seg(seq) for seq in range(1, 9)]
        path = store.write_group(0, members)
        check("组文件名 archive-00000001.ear", path.name == archive_file_name(0) == "archive-00000001.ear",
              path.name)
        check("数据文件只有一个（无 tmp 残留）",
              sorted(p.name for p in root.iterdir()) == ["archive-00000001.ear"])

        # 2. 单段定长读取 + 读字节隔离 ----------------------------------
        total = 0
        for seg, data in members:
            store.bytes_read = 0
            store.read_calls = 0
            store.seek_offsets = []
            got, rec = store.read_segment(0, seg.edge_seq)
            check(f"#{seg.edge_seq} 归档单读字节与原片完全一致", got == data)
            check(f"#{seg.edge_seq} 只 read 该段长度（{seg.size}B），不整文件回读",
                  store.bytes_read == seg.size and store.read_calls == 1,
                  f"read={store.bytes_read}B calls={store.read_calls}")
            check(f"#{seg.edge_seq} 先 seek 到索引记录的偏移 {rec.offset}",
                  rec.offset in store.seek_offsets and store.seek_offsets[-1] == rec.offset,
                  f"seek={store.seek_offsets}")
            check(f"#{seg.edge_seq} 索引元数据回读正确（来源/序号/DISC）",
                  rec.source_id == "a" and rec.source_seq == 9000 + seg.edge_seq
                  and rec.discontinuity == (seg.edge_seq == 5)
                  and rec.pdt == seg.pdt and rec.sha256 == seg.sha256)
            total += seg.size
        check("8 段单读累计字节等于负载大小（不含头部/索引）", total == sum(s.size for s, _ in members),
              f"{total}")

        # 3. 暂停出片：不足组先落盘，再补齐重写（同文件名）--------------
        store2 = ArchiveStore(root / "partial")
        partial = [make_seg(seq) for seq in range(9, 12)]  # 只有 3 段
        p_path = store2.write_group(1, partial)
        recs = store2._load_index(1)
        check("暂停期不足组落盘：索引段数=3", len(recs) == 3 and [r.edge_seq for r in recs] == [9, 10, 11])
        got10, _ = store2.read_segment(1, 10)
        check("不足组中的段可单段取回且字节一致", got10 == partial[1][1])

        full = [make_seg(seq) for seq in range(9, 17)]  # 补齐到 8 段
        same_path = store2.write_group(1, full)
        check("恢复后补齐仍写同一个组文件（文件名/组号不变）", same_path == p_path)
        recs2 = store2._load_index(1)
        check("补齐后索引段数=8 且序号连续 9..16",
              len(recs2) == 8 and [r.edge_seq for r in recs2] == list(range(9, 17)))
        for seg, data in full:
            got, _ = store2.read_segment(1, seg.edge_seq)
            assert got == data
        check("补齐重写后 8 段逐段哈希全部一致", True)
        check("补齐重写没有留下 tmp 文件",
              all(not p.name.startswith(".") for p in (root / "partial").iterdir()))

        # 4. 故障注入 -----------------------------------------------------
        store2.fault_injection = True
        raised = False
        before = set(p.name for p in (root / "partial").iterdir())
        try:
            store2.write_group(2, [make_seg(17)])
        except OSError as exc:
            raised = True
            err = str(exc)
        after = set(p.name for p in (root / "partial").iterdir())
        check("故障注入时 write_group 抛 OSError", raised and "fault_injection" in err, err if raised else "")
        check("写失败不产生新文件/半文件/tmp 残留", before == after, f"{before ^ after}")
        store2.fault_injection = False
        store2.write_group(2, [make_seg(17)])
        check("关闭故障后写入恢复成功", (root / "partial" / archive_file_name(2)).exists())

        # 5. 启动扫描恢复 -------------------------------------------------
        fresh = ArchiveStore(root / "partial")
        catalog = fresh.scan_existing()
        check("scan_existing 恢复 9..17 共 9 个段索引",
              sorted(catalog) == list(range(9, 18)), str(sorted(catalog)))
        check("扫描恢复的记录含组归属与 sha256",
              catalog[10].sha256 == partial[1][0].sha256 and catalog[16].length == 1880)

        # 6. 损坏检测 -----------------------------------------------------
        bad_dir = root / "corrupt"
        bad_store = ArchiveStore(bad_dir)
        bad_store.write_group(0, [make_seg(1)])
        bad_file = bad_dir / archive_file_name(0)
        raw = bytearray(bad_file.read_bytes())
        raw[HEADER_SIZE + 5] ^= 0xFF  # 篡改负载区一个字节
        bad_file.write_bytes(raw)
        bad_store._index_cache.clear()
        integrity_ok = False
        try:
            bad_store.read_segment(0, 1)
        except ArchiveIntegrityError:
            integrity_ok = True
        check("负载字节被篡改时 sha256 校验抛 ArchiveIntegrityError", integrity_ok)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print(f"\n== 归档单元测试: {passed}/{len(CHECKS)} 通过, {failed} 失败 ==")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
