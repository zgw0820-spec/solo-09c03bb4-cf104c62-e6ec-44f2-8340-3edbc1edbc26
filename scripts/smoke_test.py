#!/usr/bin/env python3
"""端到端冒烟/验收测试：驱动原生三进程栈（或 Compose 映射端口）。

覆盖需求点：
- 网页与静态资源可访问；
- 边缘 M3U8 最近三段、MEDIA-SEQUENCE 连续、每段带 PDT；
- 已发布分片地址/内容固定（重复下载哈希一致 + immutable 缓存头）；
- prepare 期间旧路照常出片；
- 缺段（停出片 / 大延迟）与取片失败（断线 503）均沿用旧路并给出原因；
- 成功切换：新源首段 edge_seq=末段+1、带 EXT-X-DISCONTINUITY、节目时间对齐；
- 各路回源分片字节数统计准确；
- 原源进程离线后，边缘已发布（含已滑出三段窗口）的分片仍可下载。

用法：/workspace/.venv/bin/python scripts/smoke_test.py
环境变量可覆盖 EDGE_URL / SOURCE_A_URL / SOURCE_B_URL。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import signal
import subprocess
import time
import urllib.error
import urllib.request

import httpx

EDGE = os.getenv("EDGE_URL", "http://127.0.0.1:8080")
SA = os.getenv("SOURCE_A_URL", "http://127.0.0.1:18081")
SB = os.getenv("SOURCE_B_URL", "http://127.0.0.1:18082")
ROOT = pathlib.Path(__file__).resolve().parent.parent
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


def kill_source_process(sid: str) -> int | None:
    """扫描 /proc 找到 SOURCE_ID=<sid> 的 source/server.py 进程并 SIGTERM。

    只匹配 python 解释器进程，避免误杀命令行中含有同样字符串的 shell 包装器。
    """
    target_pid = None
    self_pid = os.getpid()
    for proc in pathlib.Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        if pid == self_pid:
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes().split(b"\x00")
            env = (proc / "environ").read_bytes().split(b"\x00")
        except (ProcessLookupError, PermissionError, FileNotFoundError):
            continue
        if not cmdline or b"python" not in cmdline[0].lower():
            continue
        cmd_text = b" ".join(cmdline)
        env_text = b"\n".join(env)
        if b"source/server.py" in cmd_text and f"SOURCE_ID={sid}".encode() in env_text:
            target_pid = pid
            break
    if target_pid:
        os.kill(target_pid, signal.SIGTERM)
        return target_pid
    return None


def port_open(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    t_start = time.time()
    c = httpx.Client(base_url=EDGE, timeout=10.0)
    ca = httpx.Client(base_url=SA, timeout=10.0)
    cb = httpx.Client(base_url=SB, timeout=10.0)

    print(f"== 目标: edge={EDGE} source-a={SA} source-b={SB} ==", flush=True)

    # 0. 健康检查 -------------------------------------------------------------
    wait_until(lambda: c.get("/healthz").status_code == 200, 30, label="edge health")
    wait_until(lambda: ca.get("/healthz").status_code == 200, 30, label="source-a health")
    wait_until(lambda: cb.get("/healthz").status_code == 200, 30, label="source-b health")
    check("三个服务健康检查通过", True)

    # 1. 网页与静态资源 -------------------------------------------------------
    html = c.get("/").text
    check("首页 HTML 可访问且含值班台标题", "HLS 边缘切流值班台" in html)
    for asset in ("/static/app.js", "/static/styles.css", "/static/vendor/hls.min.js"):
        r = c.get(asset)
        check(f"静态资源 {asset} 200", r.status_code == 200 and len(r.content) > 1000,
              f"{r.status_code} {len(r.content)}B")

    # 2. 等待边缘形成三段窗口（全部来自 A）------------------------------------
    def state():
        return c.get("/api/state").json()

    def wait_initial_window():
        d = state()
        win = d["edge"]["playlist_window"]
        if len(win) == 3 and all(w["source_id"] == "a" for w in win):
            return d
        return None

    st = wait_until(wait_initial_window, timeout=30, interval=0.5, label="edge 3 段 A 窗口")
    win = st["edge"]["playlist_window"]
    seqs = [w["edge_seq"] for w in win]
    check("边缘清单保留最近三段", len(win) == 3, f"edge_seq={seqs}")
    check("边缘媒体序号连续递增", seqs == list(range(seqs[0], seqs[0] + 3)), str(seqs))
    check("初始在播源为 A", st["edge"]["active_source"] == "a", st["edge"]["active_source"])

    pl = c.get("/edge/playlist.m3u8", headers={"Cache-Control": "no-cache"}).text
    check("M3U8 含 EXTM3U 与 TARGETDURATION:2",
          pl.startswith("#EXTM3U") and "#EXT-X-TARGETDURATION:2" in pl)
    check("MEDIA-SEQUENCE 等于窗口最早段序号",
          f"#EXT-X-MEDIA-SEQUENCE:{seqs[0]}" in pl, pl.splitlines()[4] if len(pl.splitlines()) > 4 else "")
    check("初始清单没有 DISCONTINUITY", "DISCONTINUITY" not in pl)
    check("清单每段都标注节目时间 PDT", pl.count("#EXT-X-PROGRAM-DATE-TIME:") == 3)
    check("清单使用相对固定地址 seg/<seq>.ts",
          all(f"seg/{s}.ts" in pl for s in seqs))

    # 源清单侧也有 PDT 标注（两路源各自标注每个两秒整段的节目时间）
    sa_pl = ca.get("/hls/live.m3u8").text
    sb_pl = cb.get("/hls/live.m3u8").text
    check("源 A M3U8 每段带 PDT 且 EXTINF 2s",
          sa_pl.count("#EXT-X-PROGRAM-DATE-TIME:") >= 3 and "#EXTINF:2.000," in sa_pl)
    check("源 B M3U8 每段带 PDT 且 EXTINF 2s",
          sb_pl.count("#EXT-X-PROGRAM-DATE-TIME:") >= 3 and "#EXTINF:2.000," in sb_pl)
    sa_pdts = [l for l in sa_pl.splitlines() if l.startswith("#EXT-X-PROGRAM-DATE-TIME:")]
    sb_pdts = [l for l in sb_pl.splitlines() if l.startswith("#EXT-X-PROGRAM-DATE-TIME:")]
    check("双源共享节目时间网格（近期 PDT 有交集）",
          bool(set(sa_pdts) & set(sb_pdts)), f"A末={sa_pdts[-1:] } B末={sb_pdts[-1:]}")

    # 固定内容：下载三段并记录哈希；校验缓存头
    fixed_hashes: dict[int, str] = {}
    for w in win:
        r = c.get(f"/edge/seg/{w['edge_seq']}.ts")
        ok = r.status_code == 200 and r.content[:1] == b"\x47"
        h = sha256_bytes(r.content)
        fixed_hashes[w["edge_seq"]] = h
        check(f"边缘分片 #{w['edge_seq']} 下载为 TS(0x47)", ok,
              f"{r.status_code} {len(r.content)}B sha={h[:12]}")
        check(f"分片 #{w['edge_seq']} 内容哈希与状态一致", h == w["sha256"])
        check(f"分片 #{w['edge_seq']} 不可变缓存头",
              "immutable" in r.headers.get("cache-control", "").lower()
              and r.headers.get("etag", "").strip('"') == w["sha256"],
              r.headers.get("cache-control", ""))
    r_dl = c.get(f"/edge/download/{seqs[0]}")
    check("下载端点带 attachment 文件名",
          r_dl.status_code == 200 and "attachment" in r_dl.headers.get("content-disposition", ""),
          r_dl.headers.get("content-disposition", ""))
    # 重复下载内容固定
    again = c.get(f"/edge/seg/{seqs[1]}.ts").content
    check("同一地址重复下载内容完全一致", sha256_bytes(again) == fixed_hashes[seqs[1]])

    # 3. prepare 期间旧路照常出片 ------------------------------------------------
    pub_before_prepare = st["edge"]["total_published"]
    r = c.post("/api/switch/prepare", json={"target": "b"})
    check("prepare 到 B 返回 200", r.status_code == 200, str(r.status_code))
    st = state()
    check("状态进入 preparing/pending=b",
          st["edge"]["phase"] == "preparing" and st["edge"]["pending_target"] == "b")
    wait_until(lambda: state()["sources"]["b"]["prepare"]["ok"] is True,
               8, label="B 预检成功")
    pf = state()["sources"]["b"]["prepare"]
    check("B 预检给出最新序号与节目时间",
          pf["latest_seq"] is not None and bool(pf["latest_pdt"]), json.dumps(pf, ensure_ascii=False)[:200])

    print("… 观察 5.5s，确认准备期间旧路 A 继续出片 …", flush=True)
    time.sleep(5.5)
    st = state()
    pub_during = st["edge"]["total_published"] - pub_before_prepare
    check("准备期间旧路 A 仍在出片（新增发布≥1）", pub_during >= 1, f"新增 {pub_during} 段")
    check("准备期间尚未切换（active 仍 A，窗口仍全 A）",
          st["edge"]["active_source"] == "a"
          and all(w["source_id"] == "a" for w in st["edge"]["playlist_window"]))
    a_bytes_during = st["sources"]["a"]["stats"]["bytes_fetched"]
    check("准备期间 A 回源字节数持续增长", a_bytes_during > 0, f"A bytes={a_bytes_during}")

    # 4. 失败 F1：目标 B 暂停出片 -> 缺段，沿用 A -------------------------------
    r = c.post("/api/control/b/produce", json={"enabled": False})
    check("经边缘代理暂停 B 出片", r.status_code == 200 and r.json().get("ok"), str(r.status_code))
    pub_before_commit = state()["edge"]["total_published"]
    r = c.post("/api/switch/commit")
    check("commit 已排队", r.status_code == 200 and r.json().get("armed"), str(r.status_code))

    err = wait_until(lambda: state()["edge"]["switch_error"], 14, label="F1 切换失败原因")
    st = state()
    check("F1 原因类型为 missing_segment", err["reason"] == "missing_segment", err["reason"])
    check("F1 原因文案含节目时间对齐说明", "节目时间" in err["detail"] and "缺少" in err["detail"],
          err["detail"][:180])
    check("F1 失败后沿用旧路 A", st["edge"]["active_source"] == "a" and st["edge"]["phase"] == "serving")
    check("F1 边界旧路段照常发布（发布数增加）",
          st["edge"]["total_published"] > pub_before_commit,
          f"{pub_before_commit} -> {st['edge']['total_published']}")
    newest = st["edge"]["playlist_window"][-1]
    check("F1 失败后清单最新段仍来自 A 且无 DISC",
          newest["source_id"] == "a" and newest["discontinuity"] is False,
          f"#{newest['edge_seq']} {newest['source_id']} disc={newest['discontinuity']}")
    check("事件日志记录 switch_failed",
          any(e["kind"] == "switch_failed" for e in st["edge"]["events"]))

    # 5. 失败 F2：目标 B 断线（503）-> 取片/清单失败，沿用 A --------------------
    r = c.post("/api/control/b/disconnect", json={"disconnected": True})
    check("经边缘代理置 B 断线", r.status_code == 200 and r.json().get("ok"))
    c.post("/api/switch/prepare", json={"target": "b"})
    c.post("/api/switch/commit")
    err2 = wait_until(lambda: state()["edge"]["switch_error"], 14, label="F2 断线失败原因")
    st = state()
    check("F2 原因类型为 source_unreachable（断线）",
          err2["reason"] == "source_unreachable", err2["reason"])
    check("F2 原因文案包含 HTTP/连接错误信息",
          "503" in err2["detail"] or "M3U8" in err2["detail"] or "Error" in err2["detail"],
          err2["detail"][:200])
    check("F2 失败后仍沿用 A", st["edge"]["active_source"] == "a")
    # 页面通过 /api/state 即可显示原因（此处断言字段完整）
    check("页面状态包含可展示的错误结构",
          bool(st["edge"]["switch_error"]["detail"]) and bool(st["edge"]["switch_error"]["at"]))

    # 恢复 B 链路
    c.post("/api/control/b/disconnect", json={"disconnected": False})
    c.post("/api/control/b/produce", json={"enabled": True})
    time.sleep(1.0)

    # 6. 失败 F3：B 延迟过大 -> 边界槽位在宽限内不可见 = 缺段 -------------------
    c.post("/api/control/b/latency", json={"seconds": 5.0})
    c.post("/api/switch/prepare", json={"target": "b"})
    c.post("/api/switch/commit")
    err3 = wait_until(lambda: state()["edge"]["switch_error"], 14, label="F3 延迟缺段")
    st = state()
    check("F3 高延迟导致 missing_segment", err3["reason"] == "missing_segment", err3["reason"])
    check("F3 仍沿用 A", st["edge"]["active_source"] == "a")
    c.post("/api/control/b/latency", json={"seconds": 0.0})
    time.sleep(1.0)

    # 7. 成功切换 A -> B -------------------------------------------------------
    last_seq_before = state()["edge"]["last_edge_seq"]
    b_bytes_before = state()["sources"]["b"]["stats"]["bytes_fetched"]
    b_segs_before = state()["sources"]["b"]["stats"]["segments_fetched"]
    check("切换前 B 从未被边缘取过分片（仅预检清单）",
          b_segs_before == 0 and b_bytes_before == 0,
          f"b_segs={b_segs_before} b_bytes={b_bytes_before}")

    r = c.post("/api/switch/prepare", json={"target": "b"})
    check("成功场景 prepare 200", r.status_code == 200)
    wait_until(lambda: state()["sources"]["b"]["prepare"]["ok"] is True, 8, label="B 恢复后预检")
    c.post("/api/switch/commit")

    st = wait_until(lambda: (lambda d: d if d["edge"]["active_source"] == "b" else None)(state()),
                    16, interval=0.5, label="切换生效 active=b")
    check("切换生效：active=B", st["edge"]["active_source"] == "b")
    check("切换后 phase 回到 serving 且无错误",
          st["edge"]["phase"] == "serving" and st["edge"]["switch_error"] is None)

    win2 = st["edge"]["playlist_window"]
    new_seg = win2[-1]
    check("新源首段来自 B", new_seg["source_id"] == "b", json.dumps(new_seg, ensure_ascii=False)[:220])
    check("新源首段紧接清单末段（edge_seq = 旧末段+1）",
          new_seg["edge_seq"] == last_seq_before + 1,
          f"before={last_seq_before} new={new_seg['edge_seq']}")
    check("新源首段标记 EXT-X-DISCONTINUITY", new_seg["discontinuity"] is True)
    seqs2 = [w["edge_seq"] for w in win2]
    check("切换后窗口序号仍连续（最近三段）", seqs2 == list(range(seqs2[0], seqs2[0] + 3)), str(seqs2))

    pl2 = c.get("/edge/playlist.m3u8").text
    expected_block = (
        "#EXT-X-DISCONTINUITY\n"
        f"#EXT-X-PROGRAM-DATE-TIME:{new_seg['pdt']}\n"
        "#EXTINF:2.000,\n"
        f"seg/{new_seg['edge_seq']}.ts"
    )
    check("边缘清单中 DISCONTINUITY 紧贴新源首段", expected_block in pl2)
    check("切换后 MEDIA-SEQUENCE 为新窗口最早序号",
          f"#EXT-X-MEDIA-SEQUENCE:{seqs2[0]}" in pl2)
    # 旧末段仍在窗口中且排在新段之前
    check("旧路末段仍在最近三段窗口且位于新段之前",
          f"seg/{last_seq_before}.ts" in pl2 and pl2.find(f"seg/{last_seq_before}.ts") < pl2.find(f"seg/{new_seg['edge_seq']}.ts"))
    check("切换事件记录 success（含 from/to/edge_seq/pdt）",
          any(e["kind"] == "switch_success" and e.get("to") == "b"
              and e.get("edge_seq") == new_seg["edge_seq"] for e in st["edge"]["events"]))

    # 新段内容固定 + 字节统计精确
    r = c.get(f"/edge/seg/{new_seg['edge_seq']}.ts")
    new_data = r.content
    check("新源首段下载哈希与状态一致", sha256_bytes(new_data) == new_seg["sha256"]
          and new_data[:1] == b"\x47", f"{len(new_data)}B")
    (RUN_DIR / "switch-b.ts").write_bytes(new_data)
    st = state()
    b_stats = st["sources"]["b"]["stats"]
    check("B 回源分片字节数恰好等于新首段大小（只取了这一片）",
          b_stats["bytes_fetched"] - b_bytes_before == new_seg["size"]
          and b_stats["segments_fetched"] - b_segs_before == 1,
          f"b_bytes={b_stats['bytes_fetched']} delta={b_stats['bytes_fetched']-b_bytes_before} "
          f"seg_size={new_seg['size']}")
    a_stats = st["sources"]["a"]["stats"]
    check("A 累计回源字节数与分片数均为正（旧路统计持续）",
          a_stats["bytes_fetched"] > 0 and a_stats["segments_fetched"] >= 3,
          f"A bytes={a_stats['bytes_fetched']} segs={a_stats['segments_fetched']}")

    # 8. 原源 A 离线后，已发布 A 分片（含滑出窗口者）仍可下载 --------------
    # 原生三进程栈：直接 /proc 定位并 kill 源 A 进程；
    # Compose 部署：宿主 /proc 中没有以 "source/server.py" 为命令行的进程，
    # 回退到 `docker compose stop source-a`。
    offline_method = None
    pid_a = kill_source_process("a")
    if pid_a:
        offline_method = f"kill native pid={pid_a}"
    else:
        try:
            r = subprocess.run(
                ["docker", "compose", "stop", "source-a"], cwd=ROOT,
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode == 0:
                offline_method = "docker compose stop source-a"
            else:
                print(f"  (docker compose stop 失败: {r.stderr.strip()[:200]})")
        except FileNotFoundError:
            print("  (未找到 docker CLI，且未在 /proc 发现原生源 A 进程)")
        except Exception as exc:  # noqa: BLE001
            print(f"  (docker stop 回退异常: {type(exc).__name__}: {exc})")
    check("已将原源 A 置为离线（原生 kill 或 compose stop）", offline_method is not None,
          str(offline_method))
    wait_until(lambda: not port_open(f"{SA}/healthz"), 15, interval=0.5, label="A 端口关闭")
    check("源 A 端口确实不可达", not port_open(f"{SA}/healthz"))
    time.sleep(1.0)
    retained_ok = 0
    for seq, h in fixed_hashes.items():
        r = c.get(f"/edge/seg/{seq}.ts")
        ok = r.status_code == 200 and sha256_bytes(r.content) == h
        retained_ok += int(ok)
        check(f"原源离线后边缘旧分片 #{seq} 仍可下载且内容固定", ok,
              f"HTTP {r.status_code}")
    check("全部初始三段在原源离线后仍可下载", retained_ok == len(fixed_hashes),
          f"{retained_ok}/{len(fixed_hashes)}")
    pl_after = c.get("/edge/playlist.m3u8").text
    check("原源离线后边缘清单仍正常提供最近三段",
          pl_after.count("#EXTINF:2.000,") == 3 and "#EXTM3U" in pl_after)
    # 边缘磁盘持久化：独立 TS（未归档窗口段）+ 归档组合数据文件（退窗段）
    disk_files = list((ROOT / ".data" / "edge-segments").glob("*.ts"))
    archive_files = list((ROOT / ".data" / "edge-segments" / "archive").glob("*.ear"))
    check("边缘分片已落盘保存（独立 TS 或归档数据文件至少其一）",
          len(disk_files) + len(archive_files) >= 1,
          f"独立TS={len(disk_files)} 归档文件={len(archive_files)}")

    # 9. 控制代理 404/400 与未知源 ------------------------------------------------
    r = c.post("/api/control/x/produce", json={"enabled": True})
    check("未知源控制返回 404", r.status_code == 404)
    r = c.post("/api/control/a/unknown-action", json={})
    check("未知控制动作返回 400", r.status_code == 400)
    r = c.post("/api/switch/commit")
    check("无准备时 commit 返回 409", r.status_code == 409)

    # 10. 统计快照打印（供报告引用） -------------------------------------------
    st = state()
    print("\n== 各路回源分片字节数（最终） ==", flush=True)
    for sid in ("a", "b"):
        s = st["sources"][sid]
        print(f"  源 {sid.upper()}: bytes={s['stats']['bytes_fetched']} "
              f"({s['stats']['bytes_fetched_human']}) segments={s['stats']['segments_fetched']} "
              f"playlist_checks={s['stats']['playlist_checks']}", flush=True)
    print(f"  边缘累计发布: {st['edge']['total_published']}，最新 edge_seq=#{st['edge']['last_edge_seq']}，"
          f"在播={st['edge']['active_source']}", flush=True)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    result = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "duration_seconds": round(time.time() - t_start, 1),
        "total": len(CHECKS), "passed": passed, "failed": failed,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS],
        "final_state": {
            "active": st["edge"]["active_source"],
            "total_published": st["edge"]["total_published"],
            "last_edge_seq": st["edge"]["last_edge_seq"],
            "sources": {sid: st["sources"][sid]["stats"] for sid in ("a", "b")},
        },
    }
    (RUN_DIR / "smoke-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n== 结果: {passed}/{len(CHECKS)} 通过, {failed} 失败, 耗时 {result['duration_seconds']}s ==",
          flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys_exit = main()
    except Exception as exc:  # noqa: BLE001
        print(f"[FATAL] 冒烟测试异常: {type(exc).__name__}: {exc}", flush=True)
        import traceback
        traceback.print_exc()
        sys_exit = 2
    raise SystemExit(sys_exit)
