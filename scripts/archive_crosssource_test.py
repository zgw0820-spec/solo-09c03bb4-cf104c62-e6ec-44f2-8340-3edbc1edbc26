#!/usr/bin/env python3
"""跨源旧片下载专项验收。

场景：边缘先在源 A 出片并归档 → 两阶段切换到源 B → B 续播产生的新段继续按边缘
发布顺序归档（同一归档文件可能横跨 A/B 两个来源）→ 分别下载“已归档的 A 旧片”
和“已归档的 B 旧片”，核对原链接、字节、ETag 与来源标记。
"""

from __future__ import annotations

import hashlib
import json
import os
import time

import httpx

EDGE = os.getenv("EDGE_URL", "http://127.0.0.1:8080")
SB = os.getenv("SOURCE_B_URL", "http://127.0.0.1:18082")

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


def main() -> int:
    c = httpx.Client(base_url=EDGE, timeout=15.0)
    cb = httpx.Client(base_url=SB, timeout=15.0)
    wait_until(lambda: c.get("/healthz").status_code == 200, 30, label="edge health")

    def state():
        return c.get("/api/state").json()

    def catalog():
        return c.get("/api/archive").json()

    # 1. 等 A 出满 12 段：1..8 退窗归档（全 A），记录 A 旧片基线 ----------------
    wait_until(lambda: state()["edge"]["total_published"] >= 12, timeout=40, label="A 出 12 段")
    wait_until(lambda: catalog()["data_file_count"] >= 1, timeout=20, label="A 段归档")
    a_old = 1
    r = c.get(f"/edge/seg/{a_old}.ts")
    a_baseline = {"sha": sha256_bytes(r.content), "etag": r.headers["etag"]}
    st = state()
    check("切换前 #1 为 A 来源且已归档",
          st["edge"]["active_source"] == "a"
          and any(s["edge_seq"] == 1 and s["source_id"] == "a" and s["archived"]
                  for s in catalog()["archived_segments"]))
    check("A 旧片归档后仍可原链接下载", r.status_code == 200
          and r.headers["x-edge-storage"].startswith("archive:"))

    # 2. 两阶段切换 A -> B（B 健康）--------------------------------------------
    last_before = state()["edge"]["last_edge_seq"]
    r = c.post("/api/switch/prepare", json={"target": "b"})
    check("prepare 到 B 200", r.status_code == 200, str(r.status_code))
    wait_until(lambda: state()["sources"]["b"]["prepare"]["ok"] is True, 8, label="B 预检")
    c.post("/api/switch/commit")
    st = wait_until(lambda: (lambda d: d if d["edge"]["active_source"] == "b" else None)(state()),
                    16, label="切换生效 active=b")
    b_first = st["edge"]["last_edge_seq"]
    check("B 首段紧接 A 末段", b_first == last_before + 1, f"{last_before} -> {b_first}")

    # 3. 等 B 续播足够久，使 B 段也退窗进入归档 --------------------------------
    wait_until(
        lambda: any(s["source_id"] == "b" and s["archived"]
                    for s in catalog()["archived_segments"]),
        timeout=50, label="B 段退窗归档",
    )
    cat = catalog()
    b_archived = [s for s in cat["archived_segments"] if s["source_id"] == "b"]
    a_archived = [s for s in cat["archived_segments"] if s["source_id"] == "a"]
    check("归档中同时存在 A 旧片与 B 旧片（跨源归档）",
          len(a_archived) >= 8 and len(b_archived) >= 1,
          f"A={len(a_archived)} 段 B={len(b_archived)} 段")

    # 同一归档文件可能横跨两个来源
    mixed = [f for f in cat["data_files"]
             if f["first_edge_seq"] <= b_first <= f["last_edge_seq"]]
    if mixed:
        check(f"切换边界所在归档文件 {mixed[0]['file']} 横跨 A/B 两源（按边缘发布顺序同组）", True,
              json.dumps(mixed[0], ensure_ascii=False))

    # 4. 跨源旧片下载：A 旧片与 B 旧片都用原链接，字节/ETag 不变 ----------------
    r_a = c.get(f"/edge/seg/{a_old}.ts")
    check("已归档 A 旧片 #1 原链接下载、字节与 ETag 不变",
          r_a.status_code == 200 and sha256_bytes(r_a.content) == a_baseline["sha"]
          and r_a.headers["etag"] == a_baseline["etag"]
          and r_a.headers["x-edge-storage"].startswith("archive:")
          and r_a.headers["x-source-id"] == "a",
          r_a.headers.get("x-edge-storage"))

    b_seg = b_archived[0]
    r_b1 = c.get(f"/edge/seg/{b_seg['edge_seq']}.ts")
    r_b2 = c.get(f"/edge/download/{b_seg['edge_seq']}")
    check(f"已归档 B 旧片 #{b_seg['edge_seq']} 原链接可下载且来源标记为 B",
          r_b1.status_code == 200 and r_b1.headers["x-source-id"] == "b"
          and r_b1.headers["x-edge-storage"].startswith("archive:"),
          r_b1.headers.get("x-edge-storage"))
    check("B 旧片字节与状态 sha256/ETag 一致，下载端点字节相同",
          sha256_bytes(r_b1.content) == b_seg["sha256"]
          and r_b1.headers["etag"].strip('"') == b_seg["sha256"]
          and r_b2.content == r_b1.content
          and "attachment" in r_b2.headers.get("content-disposition", ""))

    # 5. 直播清单仍是最近三段（B），归档不影响在播链路 --------------------------
    pl = c.get("/edge/playlist.m3u8").text
    win = state()["edge"]["playlist_window"]
    check("切换后直播清单仍为最近三段且全部来自 B",
          pl.count("#EXTINF:2.000,") == 3 and all(w["source_id"] == "b" for w in win))
    newest = win[-1]["edge_seq"]
    r = c.get(f"/edge/seg/{newest}.ts")
    check(f"在播窗口最新段 #{newest} 仍由内存提供", r.headers["x-edge-storage"] == "memory")

    # 6. 源 B 控制面直连正常（跨源链路本身健康）--------------------------------
    check("源 B 直连健康", cb.get("/healthz").status_code == 200)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print(f"\n== 跨源旧片下载: {passed}/{len(CHECKS)} 通过, {failed} 失败 ==", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
