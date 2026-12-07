# 验收报告：HLS 边缘切流值班台

- 日期：2026-12-06
- 交付目录：`/workspace`（git 仓库 `main`，基线提交 `3744487`；本次新增文件均在工作区，未提交）
- 结论：**功能全部实现，端到端验收脚本 74/74 通过**；Docker Compose 编排文件与镜像
  构建文件已就绪并通过 YAML/静态检查，但**本沙箱内没有 Docker 守护进程且无 root/用户
  命名空间权限，无法实际执行 `docker compose up --build`**，因此改用与 Compose 完全相同
  的代码、端口和环境变量，以三个本机进程完成了真实跑测（详见第 4、6 节与第 7 节限制）。

---

## 1. 需求对照

| 需求 | 实现位置 | 实测结论 |
| --- | --- | --- |
| FastAPI 边缘切流网页，可选源 | `edge/app/main.py`、`edge/app/static/{index.html,app.js,styles.css}` | 首页/JS/CSS/本地 hls.js 均 200；源 A/B 可点选，轮询 `/api/state` 渲染 |
| 打开边缘 M3U8、下载片段 | `/edge/playlist.m3u8`、`/edge/seg/{n}.ts`、`/edge/download/{n}`；页面「打开/下载」按钮与 hls.js 播放器 | 清单可打开；分片 `video/mp2t` 200；下载端点带 `attachment` |
| 两路源标注每个两秒整段的节目时间 | `source/server.py`（共享 `PROGRAM_BASE` 网格）、`source/media.py` | 源 A/B 清单每段均有 `#EXT-X-PROGRAM-DATE-TIME` + `#EXTINF:2.000,`；双源同序号 PDT 完全相同（如 `2026-12-06T04:23:56Z`） |
| 切换生效时新源首段紧接清单末段 | `edge/app/engine.py::_attempt_boundary_switch` | 实测 `before=12 new=13`；清单顺序 `seg/12.ts` → DISC 块 → `seg/13.ts` |
| 标记 `EXT-X-DISCONTINUITY` | `edge/app/playlist.py::render_edge_playlist`（仅切换首段 `discontinuity=True`） | 最终清单中 `#EXT-X-DISCONTINUITY` 紧贴 #13（新源 B 首段） |
| 边缘媒体序号连续递增 | `EdgeEngine.next_edge_seq` 单调分配；`MEDIA-SEQUENCE=窗口最早 edge_seq` | 多次断言窗口序号连续，如 `[11,12,13]`、最终 `MEDIA-SEQUENCE:12` |
| 已发布片段地址和内容固定 | 序号一次性分配；内存 `blob` + 磁盘 `EDGE_DATA_DIR/<seq>.ts`；`ETag=sha256`、`Cache-Control: immutable` | 同地址重复下载哈希一致；响应头 `etag` 与 `X-Content-Sha256` 等于内容哈希 |
| 清单保留最近三段 | `WINDOW_SIZE=3` | 清单恒为 3 个 `#EXTINF`；表格/API `playlist_window` 长度 3 |
| 原源离线后它们仍可下载 | 边缘独立存储，不依赖源站存活 | 冒烟中 `SIGTERM` 杀死源 A 进程、端口确认关闭后，初始三段 **#1/#2/#3 全部 HTTP 200 且哈希不变**；磁盘共 14 个 ts 文件 |
| 准备切换时旧路照常出片 | prepare 只置状态+预检，tick 照常 ingest 活动源 | prepare 后观察 5.5s，旧路 A 新增发布 3 段，active 仍为 A |
| 新源缺段/取片失败沿用旧路并显示原因 | 边界对齐尝试 + 有界宽限等待；`switch_error` 三分类（`missing_segment`/`source_unreachable`/`fetch_failed`） | F1 停 B 出片→`missing_segment`；F2 B 断线 503→`source_unreachable`；F3 B 延迟 5s→`missing_segment`；三次均 active 保持 A、A 边界段照常发布；网页横幅/事件日志展示详情 |
| 网页显示各路回源分片字节数 | `SourceRuntime.bytes_fetched`（只累计分片体字节）→ `/api/state` → 源卡「回源分片字节」+ 对比条 | 最终 A=945,264 B；成功切换时 B 字节增量**精确等于**新首段 108,852（仅取 1 片） |
| Docker Compose 启动 + 可控双源（出片/延迟/断线） | `docker-compose.yml`、`source/Dockerfile`、`edge/Dockerfile`；源控制 API 与网页代理 | 编排/YAML/导入/编译通过；控制能力在原生同代码栈上全部实测（见下）。**Compose 本身未在本沙箱执行**（无 Docker） |
| 收尾核对并试跑、写清实现/结果/未完成项 | 本报告 + `scripts/smoke_test.py` | 74 项断言全过；`git status` 核对改动 |

---

## 2. 实现内容

### 2.1 进程与编排

- `docker-compose.yml`：三个服务
  - `source-a`（镜像 `hls-lab-source:latest`，宿主 `18081→8000`，`SOURCE_ID=a`、
    `AUDIO_FREQ=440`、画面 `testsrc`）；
  - `source-b`（同镜像，`18082→8000`，`SOURCE_ID=b`、`AUDIO_FREQ=660`、画面 `testsrc2`）；
  - `edge`（`8080→8000`，`INITIAL_SOURCE=a`，通过服务名 `http://source-a:8000`、
    `http://source-b:8000` 回源；命名卷 `hls-edge-segments:/data/segments`）。
  - 三个服务均有 `/healthz` HEALTHCHECK；edge `depends_on` 双源 `service_healthy`。
- `source/Dockerfile`：`python:3.12-slim` + `ffmpeg`（Debian 源，含 libx264/AAC）+
  `requirements.txt` 锁定版本；`CMD ["python","server.py"]`。
- `edge/Dockerfile`：`python:3.12-slim` + FastAPI 栈；`COPY app ./app`；
  `CMD uvicorn app.main:app`；声明 `/data/segments` 卷与健康检查。
- 两份 `.dockerignore` 排除 `__pycache__/.venv` 等。

### 2.2 源站（`source/`）

- `server.py`：FastAPI 应用。
  - 生产循环每 0.2s 检查共享网格序号 `seq = floor((now - PROGRAM_BASE)/2)`，
    每个 2 秒槽位渲染一次分片并缓存为 `SegmentRecord`（之后同一 seq 永远返回同一字节）。
  - **延迟**：分片 `visible_at = 生成时刻 + latency`，清单与取片接口只暴露到期分片
    （延迟未到期时取片返回 404 `segment_not_yet_visible`，对边缘即“缺段”）。
  - **断线**：中间件对 `state.disconnected` 时的所有 `/hls/*` 返回 503
    `source_link_disconnected`；控制面与 `/healthz` 保持可用，便于恢复。
  - **出片开关**：`producing=false` 时生产循环跳过新网格（已产出分片照常服务）。
  - 控制接口：`GET /control/state`、`POST /control/produce|latency|disconnect|reset`。
  - HLS：`GET /hls/live.m3u8`（最近 8 个可见段，`MEDIA-SEQUENCE`、每段 PDT/EXTINF、
    `seg/<seq>.ts`）、`GET /hls/seg/{seq}.ts`（带 `X-Source-Seq/X-Program-Time` 等头、
    一年 immutable 缓存）。
- `media.py`：
  - ffmpeg 后端：`testsrc/testsrc2=320x240@25` + 正弦音（A 440Hz/B 660Hz）→
    H.264（veryfast/zerolatency、GOP=50）+ AAC 64k → MPEG-TS  stdout；
    `-output_ts_offset seq*2` 让每段时间戳落在共享节目槽位（不同段字节不同、与 PDT 对齐）；
    渲染失败自动回退纯 Python TS。
  - 零依赖兜底：手写 CRC32-MPEG、PAT/PMT、带 PTS/PCR 的 PES、MPEG-1 Layer II
    静音帧与 188 字节 TS 打包器（已用 ffmpeg 探测为可识别的 MP3/TS 流）。

### 2.3 边缘（`edge/app/`）

- `playlist.py`：源清单解析（兼容 `seg-<seq>.ts` 与 `seg/<seq>.ts`、PDT 多格式、
  `MEDIA-SEQUENCE` 兜底）；边缘清单渲染（3 段滑窗、DISC、PDT、相对 URI
  `seg/<edge_seq>.ts`）。
- `engine.py`：核心状态机与 0.25s tick。
  - 存储：`segments: dict[edge_seq, EdgeSegment]` + `blob` 内存 + 磁盘文件；
    `next_edge_seq` 从 1 单调递增；窗口固定取最大 3 个序号。
  - 回源统计：每源 `bytes_fetched`（仅分片响应体字节）、`segments_fetched`、
    `playlist_checks/errors`、最近错误与时间；控制面状态每 1s 刷新缓存。
  - 正常 ingest：拉活动源清单 → 取 `cursor+1`（启动时取最新一段建立游标；缺口时
    取最早未取段恢复）→ 取片 → 以 `discontinuity=False` 发布并推进游标；取片失败
    不推进游标，下拍重试。
  - **两阶段切换**：
    1. `prepare(target)`：校验目标、置 `phase=preparing/pending`、清旧错误、立即预检
       （清单可达性、最新 seq/PDT/窗口）；tick 期间旧路 ingest 完全不受影响，且每 1s
       刷新目标预检。
    2. `commit()`：仅置 `commit_armed`。tick 在发现活动源**下一边界段**就绪时，
       先执行 `_attempt_boundary_switch`：在 `SWITCH_BOUNDARY_GRACE=1.8s` 内轮询目标
       清单，寻找与旧路边界段 **PDT 完全相同**（同一 2s 网格槽）的分片；
       - 找到 → 取字节（计入目标统计）→ 以 `edge_seq=last+1, discontinuity=True`
         发布 → `active=target`、更新目标游标、回 `serving`、写 `switch_success` 事件；
       - 清单持续失败 → `source_unreachable`；宽限内无同槽段 → `missing_segment`
         （文案附需要的 PDT/源序号与目标近期 PDT）；取片 HTTP 失败 → `fetch_failed`。
         任一失败都记录 `switch_error` 与 `switch_failed` 事件，回到 serving，
         **随后正常发布旧路边界段**，边缘序号无空洞。
  - 所有状态通过 `state()` 快照给 API；事件保留最近 40 条（API 返回最近 15）。
- `main.py`：FastAPI/lifespan 持有引擎；页面与 `/static`（含本地 vendored
  `hls.min.js@1.5.17`，无外网依赖）；边缘 HLS 路由带 ETag/immutable/`X-*` 调试头；
  `/api/state`、`/api/switch/*`（冲突返回 409）、`/api/control/{sid}/{action}`
  同源代理源站控制（上游错误透传状态码，连接失败返回 502）、`/api/source/{sid}/playlist`
  透传。
- 网页 `static/`：深色值班台三栏（双源卡 / 切流操作 / 边缘清单），1s 轮询；
  源卡含状态灯（在线绿/暂停黄/断线红闪烁）、回源字节与对比条、出片/断线按钮、
  0–8s 延迟滑块（拖动不被轮询重建打断）、重置；切流面板含三步指示器、目标选择卡、
  准备/生效/取消、预检结果、红色原因横幅（原因中文化 + 明细）、绿色成功横幅、
  事件日志；右栏含 hls.js 播放器（Safari 回退原生 HLS）、三段表格（序号/DISC 标记/
  来源 pill/源序号/PDT/大小/SHA 前缀/打开+下载）、自动刷新的 M3U8 原文、复制地址。

### 2.4 测试与运维脚本

- `scripts/smoke_test.py`：同步 httpx 端到端验收，**74 个断言**，覆盖健康/资源、
  清单结构与序号、PDT 双源对齐、固定内容与缓存头、prepare 期间旧路出片、三种失败
  回退、成功切换全链路、字节统计精确性、杀死源 A 进程后的片段保留、API 错误码；
  产出 `.run/smoke-result.json`。
- `scripts/run-native.sh` / `stop-native.sh`：无 Docker 时的三进程启动/停止
  （自动发现 venv 与 imageio-ffmpeg 自带 ffmpeg）。

---

## 3. 实测环境

- 宿主机：Debian GNU/Linux 12 (bookworm)，内核 7.0，8 核 / 15GiB；用户 `node`
  (uid 1000)，**无 root、无 sudo、无 docker/podman/nerdctl、无 `/var/run/docker.sock`、
  `unshare -U` 被拒（用户命名空间不可用）**，因此无法运行 Docker 守护进程或
  rootless Docker。
- Python：系统 3.11.2 + 项目 venv（`/workspace/.venv`，uv 0.7.13 创建）；
  实测依赖版本 `fastapi 0.165.2 / uvicorn 0.55.0 / pydantic 2.14.4 / starlette 1.10.0 /
  httpx 0.29.0`（与 `requirements.txt` 锁定一致）；另装 `imageio-ffmpeg 0.8.2`
  提供静态 ffmpeg 9.0.2（含 `libx264`、`aac`），用于原生跑测（Docker 内改用
  Debian `ffmpeg`，命令参数相同）。
- 网络：PyPI / Debian 镜像 / jsDelivr 可达；`hls.min.js` 已下载到
  `edge/app/static/vendor/`（413,952 字节）。
- 跑法（最终一次干净复跑）：
  1. 后台启动 `source/server.py` ×2（端口 18081/18082，环境变量与 compose 对齐）；
  2. 后台启动 `uvicorn app.main:app --app-dir /workspace/edge --port 8080`
     （`SOURCE_A_URL=http://127.0.0.1:18081`、`SOURCE_B_URL=...18082`、
     `EDGE_DATA_DIR=/workspace/.data/edge-segments`）；
  3. `/workspace/.venv/bin/python -I scripts/smoke_test.py`。

> 说明：原生三进程与 Compose 三服务执行的是同一份 `source/server.py`、
> `source/media.py`、`edge/app/*`，仅进程拓扑（localhost 端口 vs compose 服务名）
> 与 ffmpeg 二进制来源不同；切流、状态机、存储、统计逻辑完全一致。

---

## 4. 实测结果（最终一次复跑，2026-12-06 04:23 UTC）

### 4.1 总览

```
== 目标: edge=http://127.0.0.1:8080 source-a=http://127.0.0.1:18081 source-b=http://127.0.0.1:18082 ==
结果: 74/74 通过, 0 失败, 耗时 21.3s
SMOKE_EXIT=0
```

`scripts/smoke_test.py` 全部 74 项 `[PASS]`，无 `[FAIL]`；结构化结果见
`.run/smoke-result.json`（`passed=74, failed=0`）。

### 4.2 切换成功时的边缘清单（冒烟结束后立即抓取，`.run/final-playlist.m3u8`）

```m3u8
#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXT-X-ALLOW-CACHE:YES
#EXT-X-MEDIA-SEQUENCE:12
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T04:23:54Z
#EXTINF:2.000,
seg/12.ts
#EXT-X-DISCONTINUITY
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T04:23:56Z
#EXTINF:2.000,
seg/13.ts
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T04:23:58Z
#EXTINF:2.000,
seg/14.ts
```

- #12 是旧源 A 末段（PDT 04:23:54）；#13 是新源 B 首段（PDT 04:23:56，
  edge_seq 恰为 `before=12 new=13`），其前一行即 `#EXT-X-DISCONTINUITY`；
  #14 为切换后 B 的正常续段（无 DISC）。窗口恒为三段，`MEDIA-SEQUENCE:12` 连续。
- 边缘日志（最终代码带 basicConfig 后）：
  ```
  2026-12-06 04:23:56,479 INFO edge.engine: 切换生效 a -> b edge_seq=13 pdt=2026-12-06T04:23:56Z
  ```

### 4.3 三种失败回退（页面 `/api/state` 拿到的原因原文，冒烟断言通过）

1. **新源停出片（缺段）**——F1：
   ```
   [PASS] F1 原因类型为 missing_segment  -- missing_segment
   新源 B 缺少紧接边界的节目整段（需要节目时间 2026-12-06T04:23:44Z，对应旧源序号
   7912；已等待 1.8s）；新源清单近期节目时间：…04:23:36Z, …04:23:38Z, …04:23:40Z,
   …04:23:42Z。可能原因：新源暂停出片、延迟过大或链路中断。
   [PASS] F1 失败后沿用旧路 A；边界旧路段照常发布（发布数增加）；最新段 #65…（首轮）
   ```
   最终轮对应日志：
   ```
   WARNING edge.engine: 切换失败，沿用旧路 a：[missing_segment] …需要节目时间
   2026-12-06T04:23:44Z，对应旧源序号 7912；已等待 1.8s …
   ```
2. **新源断线（HLS 503，取清单失败）**——F2：
   ```
   [PASS] F2 原因类型为 source_unreachable（断线）
   无法获取新源 B 的 M3U8（宽限 1.8s 内持续失败）：HTTPStatusError: Server error
   '503 Service Unavailable' for url 'http://127.0.0.1:18082/hls/live.m3u8'
   [PASS] F2 失败后仍沿用 A；页面状态包含可展示的错误结构
   ```
3. **新源延迟 5s（边界槽位宽限内不可见＝缺段）**——F3：
   ```
   [PASS] F3 高延迟导致 missing_segment
   [PASS] F3 仍沿用 A
   ```
   三次失败后 `active_source` 始终为 `a`、`phase` 回到 `serving`，且每次失败边界
   A 的下一段都被正常发布（断言 `total_published` 增长、最新段 `source_id=a,
   discontinuity=false`）。

### 4.4 准备期旧路照常出片

```
[PASS] prepare 到 B 返回 200；状态进入 preparing/pending=b
[PASS] B 预检给出最新序号与节目时间（ok=true, count=8, latest_seq=7907, …）
… 观察 5.5s …
[PASS] 准备期间旧路 A 仍在出片（新增发布≥1）  -- 新增 3 段
[PASS] 准备期间尚未切换（active 仍 A，窗口仍全 A）
```

### 4.5 固定内容 / 不可变地址 / 离线保留

- 初始窗口 #1/#2/#3 逐段下载：`HTTP 200`、首字节 `0x47`（TS 同步字节）、
  sha256 与 `/api/state` 中 `sha256` 一致；响应头：
  ```
  HTTP/1.1 200 OK
  content-type: video/mp2t
  etag: "3a110edd…"（= X-Content-Sha256 = 状态中的 sha256）
  cache-control: public, max-age=31536000, immutable
  x-edge-seq: 13
  x-source-id: b
  x-source-seq: 7918
  x-program-time: 2026-12-06T04:23:56Z
  content-length: 108852
  ```
  （上例头取自成功切换段 #13；另对 #22 的复跑同样验证。）
- 同一地址重复下载哈希一致；`/edge/download/1` 返回
  `content-disposition: attachment; filename="edge-000001-source-a.ts"`。
- 冒烟通过 `/proc` 定位并 `SIGTERM` 源 A 进程（最终轮 pid=28040），轮询确认
  `http://127.0.0.1:18081/healthz` 不可达后：
  ```
  [PASS] 原源离线后边缘旧分片 #1 仍可下载且内容固定  -- HTTP 200
  [PASS] 原源离线后边缘旧分片 #2 仍可下载且内容固定  -- HTTP 200
  [PASS] 原源离线后边缘旧分片 #3 仍可下载且内容固定  -- HTTP 200
  [PASS] 全部初始三段在原源离线后仍可下载  -- 3/3
  [PASS] 边缘分片已落盘保存  -- 14 个 ts 文件
  ```
  手工复核（更早一轮）：源 A 被杀后已滑出窗口的 `#10` 仍 `HTTP 200 78772B`。

### 4.6 回源字节数统计

最终状态（冒烟结束时刻）：
```
源 A: bytes=945264 (923.11 KB)  segments=12  playlist_checks=70
      （12 × 78772 = 945264，全部为 A 的 ffmpeg 分片）
源 B: bytes=217704 (212.60 KB)  segments=2   playlist_checks=46
      （2 × 108852 = 217704：切换首段 #13 + 续段 #14）
边缘累计发布: 14，最新 edge_seq=#14，在播=b
```
切换生效瞬间的精确断言：
```
[PASS] B 回源分片字节数恰好等于新首段大小（只取了这一片）
       -- b_bytes=108852 delta=108852 seg_size=108852
[PASS] 切换前 B 从未被边缘取过分片（仅预检清单）  -- b_segs=0 b_bytes=0
```
即网页源卡的「回源分片字节」口径准确，且预检只拉清单不计分片字节。

### 4.7 媒体可识别性与网页资源

- 切换新源首段（冒烟保存的 `.run/switch-b.ts`，B 路 ffmpeg 产物）经 ffmpeg 探测：
  ```
  Duration: 00:00:02.02, start: 15623.376778, bitrate: 430 kb/s
  Stream #0:0: Video: h264 (High), yuv420p, 320x240, 25 fps
  Stream #0:1: Audio: aac (LC), 44100 Hz, mono, 66 kb/s
  ```
  时间戳起点 15623.4s ≈ 源序号 7811×2=15622s（网格偏移生效）。
- `node --check static/app.js` 通过；脚本自动比对 `app.js` 引用的全部元素 id 与
  `index.html`，无缺失；三个静态资源（app.js 21,818B、styles.css 13,766B、
  vendor/hls.min.js 413,952B）均 200；首页含「HLS 边缘切流值班台」。
- API 边界：未知源控制 404、未知动作 400、无 prepare 直接 commit 409，均断言通过。

### 4.8 开发过程中发现并修复的问题（核对记录）

1. 源清单最初用 `seg-<seq>.ts`（连字符）而路由是 `/hls/seg/{seq}.ts`（斜杠），
   导致边缘解析出的地址 404、无法出片；统一为 `seg/<seq>.ts`，并把清单解析正则
   改为 `seg[-/](\d+)\.ts` 兼容两种写法。修复后边缘立即形成连续窗口。
2. 切换边界存在两路 ffmpeg 并发渲染的几百毫秒竞态：初版在边界只拉一次目标清单，
   健康双源也可能误判缺段；增加 `SWITCH_BOUNDARY_GRACE=1.8s` 的同槽位等待后，
   成功切换稳定（连续多轮 74/74）。
3. 每路源不同序号分片最初字节完全相同（tests rc 每次从 0 开始且编码确定性）；
   增加 `-output_ts_offset seq*2` 后不同整段字节不同、TS 时间戳与节目网格对齐，
   同序号重复渲染仍字节一致（源站只渲染一次并缓存）。
4. 冒烟脚本自身两处等待/判定写法修正（`wait_until` 返回布尔而非状态对象；
   离线判定表达式），并把杀进程扫描限定为 python 进程避免误杀 shell 包装器。

---

## 5. 复现方式

```bash
# 方式一（推荐，在有 Docker 的机器上）
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8080/
# 自动验收（Compose 端口与原生一致）：
/workspace/.venv/bin/python -I scripts/smoke_test.py   # 或任意带 httpx 的 python3

# 方式二（本沙箱实际使用的原生方式）
uv venv .venv --python /usr/bin/python3
uv pip install --python .venv/bin/python -r edge/requirements.txt imageio-ffmpeg pyyaml
bash scripts/run-native.sh
.venv/bin/python -I scripts/smoke_test.py
bash scripts/stop-native.sh
```

手动演练脚本（与冒烟同路径，可在网页上点）：准备→生效→观察
`.run/final-playlist.m3u8` 形态；对 B 设置断线/延迟/停出片后重复切换，观察
`/api/state` 的 `edge.switch_error` 与网页横幅。

---

## 6. 未完成项 / 限制（如实说明）

1. **Docker Compose 未在本环境实际构建/启动**：沙箱无 `docker`/`compose` 二进制、
   无守护进程 socket、无 root，且内核拒绝用户命名空间（`unshare -U` Operation not
   permitted），rootless Docker 也不可行。已完成的替代验证是：用项目 venv 直接运行
   与镜像内相同的 FastAPI/uvicorn 代码和锁定依赖、用 ffmpeg（imageio 静态构建，
   同样含 libx264/aac）跑相同媒体命令，三进程端口/环境变量与 compose 对齐，
   74 项断言全过。`docker-compose.yml` 已用 YAML 解析校验服务/卷/键，Dockerfile
   经逐行审查；**在具备 Docker 的环境执行 `docker compose up --build` 是下一步
   首要核对项**（预期无需改代码；唯一未在容器内验证的是 Debian ffmpeg 包与
   `python:3.12-slim` 上的依赖解析，版本均为 PyPI 可获取的锁定版本）。
2. **未做真实浏览器人工播放验证**：页面与 hls.js 已本地 vendored、JS 语法与
   DOM id 接线已校验、分片为标准 H.264/AAC TS 且 ffmpeg 可探测，但本环境没有
   可用的浏览器/无头浏览器，未截图确认播放器画面与 hls.js 对 DISCONTINUITY 的
   实际续播；API/清单/下载层面的切换语义已由冒烟完整证明。
3. **媒体为测试信号**（testsrc/testsrc2 + 正弦音），不含真实编码器画面；
   节目时间以 PDT/TS 时间戳/源序号网格标注，而非烧录在画面里（容器镜像未装
   字体/drawtext）。如需画面可见源标识，可在源 Dockerfile 加装
   `fonts-dejavu-core` 并给 ffmpeg 加 `drawtext`（代码已预留 `source_id`/`seq`
   上下文）。
4. **无鉴权/无 TLS**：定位为内网值班工具，控制接口与源控制代理均无认证；
   暴露到生产网络前应加反向代理鉴权与访问控制。
5. 边缘存储为进程内存 + 本地卷：已发布分片在单节点卷内永久保留（测试中 14 段、
   每段约 78–109KB，开销很小）；长期运行需加容量/保留策略或对象存储，当前按需求
   保证“清单外旧段在源离线后仍可下载”，未做 TTL 清理。
6. 本次按要求未执行 git commit（用户未明确要求）；所有交付物为工作区未跟踪/
   已修改文件，`.venv/`、`tools/`、`.run/`、`.data/`、`__pycache__` 已被
   `.gitignore` 排除。本次冒烟的完整输出、结构化结果 JSON 与切换瞬间清单已
   复制到 `docs/evidence/`（`smoke-output.txt`、`smoke-result.json`、
   `final-playlist.m3u8`），运行原始产物另存于 `.run/`。
