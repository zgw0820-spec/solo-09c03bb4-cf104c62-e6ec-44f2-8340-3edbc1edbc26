# HLS 边缘切流值班台

直播值班员在编码器检修前更换 HLS 源站的边缘切流网页与后端。FastAPI 实现边缘
切流服务，Docker Compose 一键启动**两路可控制的本地 HLS 源**（A=检修前旧路、
B=备用新路）和一个边缘节点；网页可选源、打开边缘 M3U8、下载片段、查看各路回源
分片字节数，并可对双源控制**出片 / 延迟 / 断线**来演练切换与失败回退。

## 核心行为（与需求逐条对应）

- 两路源各自按**共享的 2 秒节目时间网格**出片，源 M3U8 中每个整段都带
  `#EXT-X-PROGRAM-DATE-TIME` 与 `#EXTINF:2.000`。
- 切换采用两阶段协议：网页「准备切换」只做目标源预检，**旧路继续照常出片**；
  「确认生效」后，引擎在下一个 2 秒分片边界，取新源**同一节目时间槽位**的分片。
- 切换成功时，新源首段边缘序号 = 清单末段序号 + 1（紧接），并在清单中其前一行
  写入 `#EXT-X-DISCONTINUITY`；边缘 `MEDIA-SEQUENCE` 与 `edge_seq` 全局连续递增。
- 每个已发布分片有固定地址 `/edge/seg/<edge_seq>.ts`，内容一次写入后不再改变
  （内存 + 磁盘双份，`ETag`/`Cache-Control: immutable`），重复下载哈希一致。
- 边缘清单**只保留最近三段**；但所有已发布分片在原源离线/停服后仍可从边缘下载。
- 新源缺段（停出片、延迟过大）或取片失败（断线 503/连接失败）时，本次切换自动
  放弃、**沿用旧路**，旧路边界段照常发布；失败原因（含需要的节目时间、新源近期
  PDT、底层错误）通过 `/api/state` 与网页红色横幅/事件日志展示。
- 网页源卡显示每路源的**回源分片字节数 / 分片数 / 清单检查次数 / 最近错误**。

## 架构

```
浏览器(值班网页 / 播放器 hls.js / 下载)
   │  http://localhost:8080
   ▼
┌──────────────────────────── Edge (FastAPI + uvicorn) ───────────────────────────┐
│  static/index.html + app.js + styles.css + vendor/hls.min.js                    │
│  /edge/playlist.m3u8        最近三段滑窗（MEDIA-SEQUENCE=最早段 edge_seq）        │
│  /edge/seg/<n>.ts           固定地址、固定内容（内存 + /data/segments 落盘）       │
│  /edge/download/<n>        attachment 下载                                       │
│  /api/state                边缘状态机 + 双源统计 + 控制面缓存                      │
│  /api/switch/prepare|commit|cancel   两阶段切换                                  │
│  /api/control/<sid>/<act>   同源代理源站控制（produce/latency/disconnect/reset）  │
│  引擎 tick(0.25s)：拉活动源清单→取 cursor+1 分片→发布；commit 时边界对齐切换      │
└───────┬───────────────────────────────────────────────┬──────────────────────────┘
        │ http://source-a:8000                         │ http://source-b:8000
        ▼                                                ▼
┌──────────────────────┐                      ┌──────────────────────┐
│ source-a (FastAPI)   │                      │ source-b (FastAPI)    │
│ 2s 网格出片(ffmpeg)  │                      │ 2s 网格出片(ffmpeg)  │
│ testsrc  + 440Hz AAC │                      │ testsrc2 + 660Hz AAC │
│ /hls/live.m3u8       │                      │ /hls/live.m3u8        │
│ /hls/seg/<seq>.ts    │                      │ /hls/seg/<seq>.ts     │
│ /control/{produce,  │                      │ /control/{produce,  │
│  latency,disconnect,  │                      │  latency,disconnect, │
│  reset,state}        │                      │  reset,state}        │
└──────────────────────┘                      └──────────────────────┘
   宿主端口 18081                                  宿主端口 18082
```

源站分片默认用 ffmpeg 生成真实 H.264/AAC MPEG-TS（Docker 镜像内安装 ffmpeg）；
`source/media.py` 另含一个零依赖的纯 Python TS 兜底封装（PAT/PMT + 静音 MP2），
ffmpeg 不可用或渲染失败时自动回退，保证出片链路不断。每个分片的 TS 时间戳按
`seq*2s` 偏移到共享节目网格，因此不同整段字节不同、且与 PDT 对齐。

## 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录 /workspace（含 docker-compose.yml）
docker compose up --build
```

启动后：

| 入口 | 地址 |
| --- | --- |
| 值班网页 | http://localhost:8080/ |
| 边缘 M3U8 | http://localhost:8080/edge/playlist.m3u8 |
| 边缘状态 API | http://localhost:8080/api/state |
| 源 A 清单（直连） | http://localhost:18081/hls/live.m3u8 |
| 源 B 清单（直连） | http://localhost:18082/hls/live.m3u8 |

三个服务都有 `/healthz` 健康检查，edge 等待双源健康后启动；边缘分片写入命名卷
`hls-edge-segments`。

### 网页演练一次成功切流

1. 打开 http://localhost:8080/ ，确认源 A 卡片为「边缘在播」，边缘表格出现 3 段。
2. 在中栏选择「目标源 B」→ 点 **准备切换**（预检通过；左栏可见 A 仍每 2 秒出新段）。
3. 点 **确认生效（下一边界）**；约 0–2 秒后状态变绿：B 首段 `edge_seq=上一段+1`，
   清单中出现 `#EXT-X-DISCONTINUITY`，表格该段带黄色 DISC 标记。
4. 在右栏可直接「打开 M3U8」或对任一分片「下载」；播放器（hls.js，已随页面
   vendor 本地提供）可直接播放直播。

### 演练失败回退（页面上直接操作源卡）

- **新源缺段**：把源 B「出片」暂停（或把延迟拉到 5–8s）→ 对 B 准备并生效 →
  页面红色横幅显示 `missing_segment` 与所需节目时间，边缘仍在播 A，A 边界段照常发布。
- **取片失败/断线**：点源 B「模拟断线」（其 `/hls/*` 返回 503）→ 准备并生效 →
  横幅显示 `source_unreachable` 及 503 错误；点「恢复链路」即可再切。
- **原源离线后片段仍可下载**：`docker compose stop source-a` 后，用边缘表格里
  （或历史记录中的）A 分片地址仍可下载，内容哈希不变。

也可以用 curl 直接驱动（见 `scripts/smoke_test.py`）：

```bash
curl -X POST localhost:18082/control/latency \
  -H 'Content-Type: application/json' -d '{"seconds":5}'
curl -X POST localhost:8080/api/switch/prepare \
  -H 'Content-Type: application/json' -d '{"target":"b"}'
curl -X POST localhost:8080/api/switch/commit
curl -s localhost:8080/api/state | python3 -m json.tool
```

## 无 Docker 时的原生运行（开发/本沙箱验证方式）

```bash
python3 -m venv .venv            # 或: uv venv .venv --python /usr/bin/python3
.venv/bin/pip install -r edge/requirements.txt
.venv/bin/pip install imageio-ffmpeg   # 可选：提供带 libx264 的静态 ffmpeg
bash scripts/run-native.sh       # 启动 18081/18082/8080 三进程并健康检查
.venv/bin/python scripts/smoke_test.py # 74 项端到端断言
bash scripts/stop-native.sh
```

`scripts/run-native.sh` 与 Compose 跑的是同一份代码、同一套端口与环境变量语义。

## 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 值班网页 |
| GET | `/edge/playlist.m3u8` | 边缘最近三段清单 |
| GET | `/edge/seg/{n}.ts[?dl=1]` | 固定分片地址（不可变缓存） |
| GET | `/edge/download/{n}` | 附件下载 |
| GET | `/api/state` | 边缘状态机/窗口/事件/双源统计与控制态 |
| POST | `/api/switch/prepare` | `{"target":"a\|b"}` 进入准备并预检 |
| POST | `/api/switch/commit` | 排队到下一个分片边界执行 |
| POST | `/api/switch/cancel` | 取消准备 |
| POST | `/api/control/{sid}/produce` | `{"enabled":bool}` |
| POST | `/api/control/{sid}/latency` | `{"seconds":0..15}` |
| POST | `/api/control/{sid}/disconnect` | `{"disconnected":bool}` |
| POST | `/api/control/{sid}/reset` | 清空源分片并恢复默认控制 |
| GET | `/api/source/{sid}/playlist` | 透传源清单（排查用） |

## 关键环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PROGRAM_BASE` | `2026-12-06T00:00:00Z` | 双源共享节目网格原点，相同 seq ↔ 相同 PDT |
| `MEDIA_BACKEND` | `auto`（源镜像设 `ffmpeg`） | `ffmpeg`/`ts`/`auto` |
| `FFMPEG_BIN` | `ffmpeg` | ffmpeg 可执行文件 |
| `SWITCH_BOUNDARY_GRACE` | `1.8` | 边界处等待目标源同槽位分片的宽限秒数 |
| `INITIAL_SOURCE` | `a` | 边缘启动时的活动源 |
| `EDGE_DATA_DIR` | `/tmp/edge-segments`（镜像 `/data/segments`） | 边缘分片落盘目录 |

## 目录

```
docker-compose.yml        三服务编排（双源 + 边缘 + 持久卷）
source/                   源站：server.py（FastAPI 控制+HLS）、media.py（分片生成）、Dockerfile
edge/                     边缘：app/main.py（路由/代理）、engine.py（切流状态机）、
                          app/playlist.py（M3U8 解析/渲染）、app/static/（网页+hls.js）、Dockerfile
scripts/                  run-native.sh / stop-native.sh / smoke_test.py（74 项验收）
docs/evidence/            最近一次 74/74 冒烟输出、结果 JSON 与切换清单证据
REPORT.md                 实现内容、实测结果与未完成项
```
