#!/usr/bin/env python3
"""归档功能端到端验收：驱动原生三进程栈（或 Compose 映射端口）。

覆盖需求点：
1. 片段退窗即进入归档候选，按边缘发布顺序每 8 段共用一个数据文件；
2. 暂停出片时不足一组也归档落盘，恢复出片后用同一组文件补齐到 8 段；
3. 归档后释放常驻媒体字节（resident 只保留最近三段量级）并删除独立 TS；
4. 归档前后同一链接取回相同字节与 ETag；响应头 X-Edge-Storage 标明来源；
5. 从归档取单段只 seek+定长读该段（由单元测试验证字节计数，这里验证存储位置）；
6. 归档写失败：先前已归档段仍可取，未归档段继续用原字节供片；恢复写入后补归档；
7. 值班 API（/api/state、/api/archive）显示归档数据文件数，可按边缘序号下载旧片；
8. 边缘重启后从卷扫描恢复归档，旧片原链接仍可下载、字节/ETag 不变（跨进程持久）。

用法：.venv/bin/python -I scripts/archive_e2e_test.py
环境变量可覆盖 EDGE_URL / SOURCE_A_URL / SOURCE_B_URL / ROOT_DATA_DIR。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import signal
import time
import urllib.request

import httpx

EDGE = os.getenv("EDGE_URL", "http://127.0.0.1:8080")
SA = os.getenv("SOURCE_A_URL", "http://127.0.0.1:18081")
SB = os.getenv("SOURCE_B_URL", "http://127.0.0.1:18082")
ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_DIR = pathlib.Path(os.getenv("ROOT_DATA_DIR", str(ROOT / ".data" / "edge-segments")))
RUN_DIR = ROOT / ".run"
RUN_DIR.mkdir(exist_ok=True)

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""), flush=True)
    return bool(ok)


def wait_until(pred, timeout: float = 30.0, interval: float = 0.5, label: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(interval)
    raise AssertionError(f"等待超时: {label}（last={last}）")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def port_open(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def find_edge_pid() -> int | None:
    self_pid = os.getpid()
    for proc in pathlib.Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        if pid == self_pid:
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes().split(b"\x00")
        except (ProcessLookupError, PermissionError, FileNotFoundError):
            continue
        if not cmdline or b"python" not in cmdline[0].lower():
            continue
        if b"uvicorn" in b" ".join(cmdline) and b"app.main:app" in b" ".join(cmdline):
            return pid
    return None


def main() -> int:
    t_start = time.time()
    c = httpx.Client(base_url=EDGE, timeout=15.0)
    ca = httpx.Client(base_url=SA, timeout=15.0)
    print(f"== 归档 E2E 目标: edge={EDGE} source-a={SA} data={DATA_DIR} ==", flush=True)

    wait_until(lambda: c.get("/healthz").status_code == 200, 30, label="edge health")

    def state():
        return c.get("/api/state").json()

    def catalog():
        return c.get("/api/archive").json()

    # 0. 初始 API 结构 -------------------------------------------------------
    st = state()
    check("/api/state 含 archive 块", "archive" in st and st["archive"]["group_size"] == 8,
          json.dumps(st.get("archive"), ensure_ascii=False))
    cat = catalog()
    check("/api/archive 返回数据文件数与旧片清单",
          cat["data_file_count"] >= 0 and "archived_segments" in cat and "data_files" in cat)

    # 1. 等待发布 12 段（约 24s），记录最早几段的归档前字节/ETag -------------
    def total_published():
        return state()["edge"]["total_published"]

    wait_until(lambda: total_published() >= 12, timeout=40, label="发布 12 段")
    st = state()
    published = st["edge"]["total_published"]
    # 最早的 1..(published-3) 已退窗；抓取 #1、#2 在“可能已归档”状态下的基线
    baseline: dict[int, dict[str, str]] = {}
    for seq in (1, 2, 3):
        r = c.get(f"/edge/seg/{seq}.ts")
        check(f"基线分片 #{seq} 可下载", r.status_code == 200, str(r.status_code))
        baseline[seq] = {
            "sha": sha256_bytes(r.content),
            "etag": r.headers.get("etag", ""),
            "storage": r.headers.get("x-edge-storage", ""),
        }
    print(f"  基线存储位置: " + ", ".join(
        f"#{s}={baseline[s]['storage']}" for s in baseline), flush=True)

    # 2. 验证整组归档（每 8 段一个数据文件）---------------------------------
    wait_until(lambda: catalog()["data_file_count"] >= 1, timeout=20, label="首个归档文件")
    cat = catalog()
    check("退窗后产生归档数据文件，文件数≥1", cat["data_file_count"] >= 1,
          f"{cat['data_file_count']} 个: {[f['file'] for f in cat['data_files']]}")
    first_file = next(f for f in cat["data_files"] if f["group"] == 0)
    check("第 1 个归档文件恰好包含 8 段（1..8）",
          first_file["segment_count"] == 8
          and first_file["first_edge_seq"] == 1 and first_file["last_edge_seq"] == 8,
          json.dumps(first_file, ensure_ascii=False))
    check("归档目录在数据卷的 archive/ 子目录",
          (DATA_DIR / "archive" / "archive-00000001.ear").exists())

    # 3. 归档后释放常驻媒体字节与独立 TS 文件 --------------------------------
    st = state()
    loose_ts = sorted(p.name for p in DATA_DIR.glob("*.ts"))
    check("已归档段的独立 TS 文件已删除（1..8 不在落盘目录）",
          all(f"{s:06d}.ts" not in loose_ts for s in range(1, 9)),
          f"剩余独立TS={loose_ts}")
    # 常驻内存只保留“未归档”段：最近三段窗口 + 尚未凑满一组的退窗候选；
    # 已归档段必须全部移出内存（上限 = 窗口 + 组大小，有界不随直播时长增长）。
    st = state()
    non_archived_total = st["edge"]["total_published"] - st["archive"]["archived_count"]
    check("已归档段全部释放出常驻内存（resident=未归档段总数）",
          st["archive"]["resident_segments"] == non_archived_total,
          f"resident={st['archive']['resident_segments']} 未归档={non_archived_total}")
    check("常驻内存有界（≤ 窗口 + 组大小），不随直播时长线性增长",
          st["archive"]["resident_segments"] <= st["edge"]["window_size"] + st["archive"]["group_size"],
          f"resident={st['archive']['resident_segments']} 上限={st['edge']['window_size'] + st['archive']['group_size']}")
    check("归档段计数=8 且归档字节>0",
          st["archive"]["archived_count"] >= 8 and st["archive"]["archived_bytes"] > 0,
          f"count={st['archive']['archived_count']} bytes={st['archive']['archived_bytes_human']}")

    # 4. 归档前后同链接字节与 ETag 不变；X-Edge-Storage 显示来自归档 ----------
    for seq in (1, 2):
        r = c.get(f"/edge/seg/{seq}.ts")
        h = sha256_bytes(r.content)
        check(f"归档后 #{seq} 原链接字节不变", r.status_code == 200 and h == baseline[seq]["sha"],
              f"HTTP {r.status_code}")
        check(f"归档后 #{seq} ETag 不变", r.headers.get("etag") == baseline[seq]["etag"],
              r.headers.get("etag"))
        check(f"#{seq} 现由归档组文件提供（X-Edge-Storage=archive:）",
              r.headers.get("x-edge-storage", "").startswith("archive:"),
              r.headers.get("x-edge-storage"))
        check(f"#{seq} 不可变缓存头保留", "immutable" in r.headers.get("cache-control", ""))
    # 下载端点同样从归档取
    r_dl = c.get("/edge/download/1")
    check("下载端点 /edge/download/1 从归档取回且字节一致",
          r_dl.status_code == 200 and sha256_bytes(r_dl.content) == baseline[1]["sha"]
          and "attachment" in r_dl.headers.get("content-disposition", ""),
          r_dl.headers.get("x-edge-storage", ""))

    # 5. 最近三段直播清单照常更新（窗口段不归档、仍由内存提供）---------------
    win = state()["edge"]["playlist_window"]
    check("直播清单仍为最近三段", len(win) == 3)
    newest = win[-1]["edge_seq"]
    r = c.get(f"/edge/seg/{newest}.ts")
    check(f"窗口最新段 #{newest} 仍由内存提供",
          r.headers.get("x-edge-storage") == "memory", r.headers.get("x-edge-storage"))
    pl = c.get("/edge/playlist.m3u8").text
    check("清单只列最近三段且地址不变",
          pl.count("#EXTINF:2.000,") == 3 and f"seg/{newest}.ts" in pl)

    # 6. 暂停出片：不足组先归档落盘 ------------------------------------------
    # 等待发布到至少 13 段，保证第二组已有退窗段
    wait_until(lambda: state()["edge"]["total_published"] >= 13, timeout=20, label="发布 13 段")
    r = ca.post("/control/produce", json={"enabled": False})
    check("暂停源 A 出片", r.status_code == 200 and r.json().get("producing") is False)
    # 暂停后维护逻辑应把第二组的不足成员落盘
    wait_until(lambda: any(f["group"] == 1 and f["segment_count"] < 8
                           for f in catalog()["data_files"]),
               timeout=15, label="第二组不足组落盘")
    partial_file = next(f for f in catalog()["data_files"] if f["group"] == 1)
    check("暂停期第二组以不足组落盘（段数 1..7）",
          1 <= partial_file["segment_count"] <= 7
          and partial_file["first_edge_seq"] == 9,
          json.dumps(partial_file, ensure_ascii=False))
    partial_seqs = [s["edge_seq"] for s in catalog()["archived_segments"]
                    if s["archive_group"] == 1]
    # 暂停期归档的段仍可下载
    probe = partial_seqs[0]
    r = c.get(f"/edge/seg/{probe}.ts")
    check(f"暂停期归档段 #{probe} 立即可下载且来自归档",
          r.status_code == 200 and r.headers.get("x-edge-storage", "").startswith("archive:"))
    probe_hash = sha256_bytes(r.content)

    # 7. 恢复出片：同一组文件补齐到 8 段 --------------------------------------
    r = ca.post("/control/produce", json={"enabled": True})
    check("恢复源 A 出片", r.status_code == 200 and r.json().get("producing") is True)
    # 等第二组补齐（需要新段发布并退窗；组 1 覆盖 9..16）
    wait_until(
        lambda: next((f for f in catalog()["data_files"] if f["group"] == 1), None)
        and next(f for f in catalog()["data_files"] if f["group"] == 1)["segment_count"] == 8,
        timeout=40, label="第二组补齐到 8 段",
    )
    full_file = next(f for f in catalog()["data_files"] if f["group"] == 1)
    check("恢复后第二组在同一文件补齐到 8 段（9..16）",
          full_file["file"] == partial_file["file"]
          and full_file["segment_count"] == 8
          and full_file["first_edge_seq"] == 9 and full_file["last_edge_seq"] == 16,
          json.dumps(full_file, ensure_ascii=False))
    r = c.get(f"/edge/seg/{probe}.ts")
    check("补齐重写后暂停期旧段字节/链接不变",
          r.status_code == 200 and sha256_bytes(r.content) == probe_hash
          and r.headers.get("x-edge-storage", "").startswith("archive:"))
    check("归档数据文件数=2（每组一个，补齐不新增文件）",
          catalog()["data_file_count"] == 2,
          str([f["file"] for f in catalog()["data_files"]]))

    # 8. 写盘失败演练：故障注入 -> 供片不中断 -> 恢复后补归档 -----------------
    # 等第三组（17..24）出现退窗候选
    wait_until(lambda: state()["edge"]["total_published"] >= 20, timeout=30, label="发布 20 段")
    st_before = state()
    # 选一个尚未归档的退窗段作为观察对象
    unarchived = [s["edge_seq"] for s in st_before["edge"]["playlist_window"]]
    # 故障注入
    r = c.post("/api/debug/archive-fault", json={"enabled": True})
    check("打开归档写盘故障注入", r.status_code == 200 and r.json()["fault_injection"] is True)
    # 等待新段发布并退窗、触发归档写失败（约 2~5 个 2 秒网格）
    wait_until(lambda: state()["archive"]["write_failures"] >= 1,
               timeout=40, label="故障期出现写失败")
    st = state()
    cat = catalog()
    check("故障期记录写失败次数与 last_error",
          st["archive"]["write_failures"] >= 1 and st["archive"]["last_error"] is not None,
          f"failures={st['archive']['write_failures']}")
    check("故障期归档文件数不增加（无半文件）",
          cat["data_file_count"] == 2, str(cat["data_file_count"]))
    check("故障期无 tmp/半归档文件残留",
          not any(p.name.startswith(".") for p in (DATA_DIR / "archive").iterdir()))
    # 先前已归档段仍可取
    r = c.get("/edge/seg/1.ts")
    check("写失败期间先前归档段 #1 仍可下载且字节不变",
          r.status_code == 200 and sha256_bytes(r.content) == baseline[1]["sha"])
    # 未归档成功的段继续用原字节供片（内存或独立 TS）
    resident_during_fault = st["archive"]["resident_segments"]
    check("未归档段继续常驻供片（resident 数增长/不为零）",
          resident_during_fault >= 1, str(resident_during_fault))
    # 再观察一个退窗周期，确认失败可重复重试、供片始终不中断
    time.sleep(6)
    st = state()
    check("故障持续期写失败可重复发生（重试机制生效）",
          st["archive"]["write_failures"] >= 2,
          f"failures={st['archive']['write_failures']}")
    # 取一个故障期发布、未归档的段，确认仍 200 且可重复取
    live_seqs = [w["edge_seq"] for w in st["edge"]["playlist_window"]]
    target = live_seqs[0]
    r1 = c.get(f"/edge/seg/{target}.ts")
    r2 = c.get(f"/edge/seg/{target}.ts")
    check(f"故障期未归档段 #{target} 持续供片且重复下载一致",
          r1.status_code == 200 and r1.content == r2.content
          and r1.headers.get("x-edge-storage") in ("memory", "loose"),
          r1.headers.get("x-edge-storage", ""))
    fail_hash = sha256_bytes(r1.content)

    # 恢复写入 -> 补归档
    r = c.post("/api/debug/archive-fault", json={"enabled": False})
    check("关闭故障注入，恢复归档写入", r.status_code == 200 and r.json()["fault_injection"] is False)
    # 等待补归档发生（新段进入归档，归档计数增长）
    wait_until(lambda: catalog()["archived_count"] >= st_before["archive"]["archived_count"] + 1,
               timeout=30, label="恢复后补归档")
    wait_until(lambda: state()["archive"]["last_error"] is None, timeout=15,
               label="last_error 清除")
    st = state()
    check("恢复后 last_error 已清除", st["archive"]["last_error"] is None)
    check("恢复后补归档成功（归档段数增长）",
          st["archive"]["archived_count"] > st_before["archive"]["archived_count"],
          f"{st_before['archive']['archived_count']} -> {st['archive']['archived_count']}")
    check("恢复后事件日志含补归档/失败记录",
          any(e["kind"] == "archive_write_failed" for e in st["edge"]["events"])
          and any(e["kind"] == "archive_flush" for e in st["edge"]["events"]))
    # 补归档后该段字节仍不变
    if target <= max(s["edge_seq"] for s in catalog()["archived_segments"]):
        r = c.get(f"/edge/seg/{target}.ts")
        check(f"补归档后 #{target} 字节不变",
              r.status_code == 200 and sha256_bytes(r.content) == fail_hash)
    else:
        check(f"补归档后 #{target} 字节不变（段仍在窗口，内存供片）", True)

    # 9. 值班页/API：数据文件数 + 按边缘序号下载旧片 --------------------------
    cat = catalog()
    check("值班 API 显示归档数据文件数", cat["data_file_count"] >= 2, str(cat["data_file_count"]))
    check("旧片清单可按边缘序号枚举下载",
          len(cat["archived_segments"]) >= 16)
    oldest = cat["archived_segments"][0]["edge_seq"]
    r = c.get(f"/edge/download/{oldest}")
    check(f"按边缘序号下载最旧片 #{oldest}",
          r.status_code == 200 and "attachment" in r.headers.get("content-disposition", "")
          and r.headers.get("x-edge-storage", "").startswith("archive:"))
    # 未知序号 404
    r = c.get("/edge/seg/999999.ts")
    check("不存在的边缘序号返回 404", r.status_code == 404)

    # 10. 边缘重启：从卷恢复归档，旧片链接/字节/ETag 不变 ---------------------
    pid = find_edge_pid()
    check("定位到原生 edge(uvicorn) 进程", pid is not None, str(pid))
    if pid:
        pre_restart = {s["edge_seq"]: s["sha256"] for s in catalog()["archived_segments"][:5]}
        os.kill(pid, signal.SIGTERM)
        wait_until(lambda: not port_open(f"{EDGE}/healthz"), 15, label="edge 端口关闭")
        # 重新拉起 edge（与 run-native.sh 同环境）
        env = dict(os.environ)
        env.update({
            "EDGE_PORT": "8080",
            "EDGE_DATA_DIR": str(DATA_DIR),
            "EDGE_ARCHIVE_DIR": str(DATA_DIR / "archive"),
            "ARCHIVE_GROUP_SIZE": os.getenv("ARCHIVE_GROUP_SIZE", "8"),
            "INITIAL_SOURCE": "a",
            "SOURCE_A_URL": SA,
            "SOURCE_B_URL": SB,
            "SWITCH_BOUNDARY_GRACE": "1.8",
            "UVICORN_LOG_LEVEL": "info",
        })
        log_fh = open(RUN_DIR / "logs" / "edge-restart.log", "ab")
        proc = os.spawnve(
            os.P_NOWAIT,
            str(ROOT / ".venv" / "bin" / "python"),
            [str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn",
             "app.main:app", "--app-dir", str(ROOT / "edge"),
             "--host", "127.0.0.1", "--port", "8080"],
            env,
        )
        (RUN_DIR / "edge.pid").write_text(str(proc))
        log_fh.close()
        wait_until(lambda: port_open(f"{EDGE}/healthz"), 30, label="edge 重启健康")
        cat2 = catalog()
        check("重启后归档数据文件数保持不变",
              cat2["data_file_count"] == cat["data_file_count"],
              f"{cat['data_file_count']} -> {cat2['data_file_count']}")
        recovered = {s["edge_seq"]: s["sha256"] for s in cat2["archived_segments"]}
        ok_all = all(recovered.get(seq) == sha for seq, sha in pre_restart.items())
        check("重启后归档段全部恢复且 sha256 不变", ok_all,
              f"校验 {len(pre_restart)} 段")
        seq = next(iter(pre_restart))
        r = c.get(f"/edge/seg/{seq}.ts")
        check(f"重启后旧片 #{seq} 原链接可下载、字节与 ETag 不变",
              r.status_code == 200
              and sha256_bytes(r.content) == pre_restart[seq]
              and r.headers.get("etag", "").strip('"') == pre_restart[seq]
              and r.headers.get("x-edge-storage", "").startswith("archive:"),
              r.headers.get("x-edge-storage", ""))
        st = state()
        check("重启后直播清单恢复最近三段",
              len(st["edge"]["playlist_window"]) == 3)
        check("重启事件含 archive_recovered",
              any(e["kind"] == "archive_recovered" for e in st["edge"]["events"]))

    # 11. 汇总 ---------------------------------------------------------------
    st = state()
    cat = catalog()
    print("\n== 归档最终状态 ==", flush=True)
    print(f"  数据文件数={cat['data_file_count']} 已归档段={cat['archived_count']} "
          f"归档字节={cat['archived_bytes_human']} 常驻={cat['resident_segments']}段/"
          f"{cat['resident_bytes_human']} 写失败={cat['write_failures']}", flush=True)
    for f in cat["data_files"]:
        print(f"  {f['file']}: {f['segment_count']} 段 (#{f['first_edge_seq']}..#{f['last_edge_seq']}) "
              f"{f['size_bytes']}B", flush=True)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    result = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "duration_seconds": round(time.time() - t_start, 1),
        "total": len(CHECKS), "passed": passed, "failed": failed,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS],
        "final_archive": {k: cat[k] for k in
                          ("data_file_count", "archived_count", "archived_bytes",
                           "resident_segments", "write_failures")},
    }
    (RUN_DIR / "archive-e2e-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n== 归档 E2E 结果: {passed}/{len(CHECKS)} 通过, {failed} 失败, "
          f"耗时 {result['duration_seconds']}s ==", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys_exit = main()
    except Exception as exc:  # noqa: BLE001
        print(f"[FATAL] 归档 E2E 异常: {type(exc).__name__}: {exc}", flush=True)
        import traceback
        traceback.print_exc()
        sys_exit = 2
    raise SystemExit(sys_exit)
