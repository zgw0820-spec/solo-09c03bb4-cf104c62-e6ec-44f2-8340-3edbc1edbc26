# 验收报告：HLS 边缘切流值班台 —— 退窗分片归档

- 日期：2026-12-07
- 交付目录：`/workspace`（git 仓库 `main`，基线提交 `6ac89df`；本次新增/修改文件均在工作区）
- 本次主题：在既有双源边缘切流平台上新增**退窗分片归档**（每 8 段一个组合数据文件、
  暂停先落不足组/恢复补齐、写失败续归档、值班页归档面板与按序号下载旧片），并保持
  原有切流能力 74/74 全绿。
- 结论：归档单元测试 **48/48**、切流冒烟 **74/74**、归档端到端 **54/54**、跨源旧片
  下载 **12/12** 全部通过；Docker Compose 编排已更新并通过 YAML/静态检查
  （本沙箱无 Docker 守护进程，沿用与 Compose 同代码/同端口/同环境变量的原生三进程实测）。

---

## 1. 需求对照（本次归档需求逐条）

| 需求 | 实现位置 | 实测结论 |
| --- | --- | --- |
| 片段一退窗就进入归档 | `engine.py::_archive_maintenance`/`_eligible_for_archive`（每 0.25s tick，清单窗口外即候选） | 发布 12 段后 1..8 全部归档，9..12 仍在窗口/候选区 |
| 按边缘发布顺序每 8 段共用一个数据文件 | `archive.py::group_for_edge_seq`（`(edge_seq-1)//8`），文件 `archive-00000001.ear`… | 第 1 文件恰含 1..8 共 8 段、631,488B；第 2 文件 9..16 |
| 暂停出片时归档未满的一组 | `_active_source_paused` 为真时不足组也 `_flush_group` | 暂停后第二组以 5 段（9..13）不足组落盘 |
| 恢复出片后补齐这一组 | `partial_groups` 识别未满归档组，同组新退窗段触发**同名文件整体原子重写** | 恢复后同一 `archive-00000002.ear` 补齐到 8 段（9..16），不新增文件 |
| 归档后释放常驻媒体字节和独立 TS | `_flush_group` 成功后 `blob.pop` + `unlink(00000N.ts)` | 1..8 独立 TS 全部删除；`resident_segments` 恒等于未归档段总数，且 ≤ 窗口+组大小（有界） |
| 最近三段直播清单照常更新 | 归档只作用于窗口外段，`render_edge_playlist` 不变 | 清单恒 3 个 `#EXTINF`；窗口最新段 `X-Edge-Storage=memory` |
| 归档前后原链接取回相同字节和 ETag | 归档容器按 sha256 校验存储；`ETag=sha256`、immutable 头不变 | #1/#2 归档前后哈希与 ETag 完全一致；`/edge/download/1` 同样一致 |
| 从归档取单段只读该段 | `archive.py::read_segment`：一次 `seek(offset)` + 一次定长 `read(length)` | 单测包装 open 计数：每次只 read 该段 1880B、调用 1 次、seek 到记录偏移 |
| 写盘失败时先前归档段仍可取 | 失败只记 `last_error`+退避，不动已归档文件与索引 | 故障注入期间 #1 仍 200 且字节不变；无 tmp/半文件残留 |
| 没归档成功的段继续用原字节供片 | 失败不清理 `blob`/独立 TS | 故障期未归档段持续 200、重复下载一致，`X-Edge-Storage=memory` |
| 恢复写入后补归档 | `POST /api/debug/archive-fault {enabled:false}` 解除退避，下 tick 重写 | 恢复后归档段计数增长、`last_error` 清除、事件含 `archive_write_failed`+`archive_flush` |
| 值班页显示归档数据文件数 | `/api/state` 新增 `archive` 块；`/api/archive` 返回 `data_file_count`/文件清单/旧片索引；网页归档面板 | API 与页面均显示文件数、已归档段/字节、常驻内存、写失败次数与错误横幅 |
| 可按边缘序号下载旧片 | 归档面板每行“打开/下载”，走原固定地址 `/edge/seg/<n>.ts`、`/edge/download/<n>` | 最旧片与跨源 A/B 旧片均 200 下载，`attachment` 文件名正确 |
| 可启动的 Docker Compose | `docker-compose.yml` 增加 `EDGE_ARCHIVE_DIR`/`ARCHIVE_GROUP_SIZE`，归档位于持久卷内 | YAML 解析与键校验通过；原生三进程同代码实测（沙箱无 Docker，见第 6 节限制） |
| 试跑跨源旧片下载与写盘后续归档 | `scripts/archive_crosssource_test.py`、`scripts/archive_e2e_test.py` | 12/12、54/54 通过 |

---

## 2. 实现内容

### 2.1 归档容器格式（新增 `edge/app/archive.py`）

- 魔数 `EDGEAR1\n` + 版本/组号/段数/索引偏移的 32 字节定长头；负载区按发布顺序
  首尾拼接原始 TS；索引区每条 160 字节定长记录（edge_seq、source_seq、offset、
  length、32 字节 sha256、定宽 source_id/pdt/published_at、discontinuity 标志）。
- 写入：临时文件 → `flush`+`fsync` → `os.replace` 原子改名 → 目录 fsync；
  补齐不足组时以**完整成员列表整体重写同一文件名**，读请求在重写期间始终看到完整旧文件。
- 单段读：读索引（按文件 mtime 缓存）→ `seek(该段 offset)` → `read(该段 length)`，
  读出后立即用 sha256 校验，损坏抛 `ArchiveIntegrityError`。
- `scan_existing()`：启动扫描 `archive-*.ear` 重建 `edge_seq -> 记录` 目录，
  支撑边缘重启后旧片链接不失效。
- 故障注入开关 `fault_injection`：置位后所有 `write_group` 抛 `OSError`，供演练。

### 2.2 引擎集成（`edge/app/engine.py`）

- `EdgeSegment` 增加 `archived`/`archive_group`；`blob` 语义改为**仅未归档段的常驻
  字节**，归档成功即弹出并删除独立 TS；元数据字典永久保留（体积小）。
- 每 tick 在回源取片后执行 `_archive_maintenance`：
  - 整组（8 段且全退窗）立即归档；
  - 活动源 `producing=false`（暂停出片）时，未满组也落盘；
  - `partial_groups` 跟踪“已落盘但未满”的组，恢复出片、同组有新退窗段时整体补齐；
  - 写失败：记录 `archive_write_failed` 事件与 `last_error`，2~2.5s 随机退避后重试，
    全程不清理原字节；成功后清除错误并标记 `resumed_after_failure`。
- `get_segment` 返回三级存储位置 `memory`/`loose`/`archive:<file>`；路由在线程池
  调用，归档 seek/read 不阻塞事件循环。
- `_recover_archived_segments`：启动先扫归档目录恢复已归档段，再把归档前崩溃残留的
  独立 TS 登记为未归档段，交由后续调度补归档；`next_edge_seq` 接续历史最大序号。
- `state()` 增加 `archive` 统计块；新增 `archive_catalog()` 供 `/api/archive`。

### 2.3 API 与值班页（`edge/app/main.py`、`edge/app/static/`）

- 新增 `GET /api/archive`（文件清单、旧片索引、常驻内存、写失败状态）与
  `POST /api/debug/archive-fault`（演练开关）。
- 分片响应新增 `X-Edge-Storage` 调试头，直观区分内存/独立 TS/归档来源；
  `ETag`、`Cache-Control: immutable` 与归档前完全一致。
- 网页右栏新增「④ 退窗分片归档」面板：6 个统计格（**归档数据文件数**、已归档分片、
  归档字节、常驻内存分片/字节、写盘失败次数、每组段数）、故障红色横幅、可按边缘
  序号打开/下载的旧片表格；事件日志识别 `archive_flush`/`archive_write_failed`/
  `archive_recovered`/`archive_fault_toggle`。

### 2.4 编排与脚本

- `docker-compose.yml`：edge 增加 `EDGE_ARCHIVE_DIR=/data/segments/archive`、
  `ARCHIVE_GROUP_SIZE=8`；归档目录落在既有持久卷 `hls-edge-segments` 内，容器重建保留。
- `scripts/run-native.sh` 同步新增两个环境变量。
- 新增测试：
  - `scripts/archive_unit_test.py`：归档格式/原子写/单段定长读/不足组补齐/故障注入/
    启动扫描/损坏检测，**48 项**；
  - `scripts/archive_e2e_test.py`：起真实三进程栈，覆盖整组归档、内存与独立 TS 释放、
    字节/ETag 不变、暂停不足组→恢复补齐、故障注入→供片不中断→恢复补归档、值班 API、
    边缘 kill 后从卷恢复，**54 项**；
  - `scripts/archive_crosssource_test.py`：A→B 切换后验证同一归档文件横跨两源、
    已归档 A 旧片与 B 旧片都能原链接下载，**12 项**。
- 原 `scripts/smoke_test.py` 的落盘断言更新为“独立 TS 或归档文件至少其一”，
  其余 74 项切流验收不变。

---

## 3. 实测环境与跑法

- 宿主机 Debian 12 / 内核 7.0，用户 `node`（无 root、无 Docker 守护进程）；
  Python 3.11.2 + 项目 venv（uv 0.7.13，fastapi/uvicorn/httpx 锁定版本），
  ffmpeg 由 `imageio-ffmpeg` 提供静态二进制。
- 每个套件均在**干净数据目录 + 全新三进程**上运行（`stop-native` → 清空
  `.data/edge-segments` → `run-native`），避免套件间状态污染；切流冒烟末尾会
  SIGTERM 源 A，因此后续套件必须重启栈。

```bash
bash scripts/run-native.sh
.venv/bin/python -I scripts/archive_unit_test.py      # 48/48
.venv/bin/python -I scripts/smoke_test.py             # 74/74（末尾杀源 A，需重启栈）
.venv/bin/python -I scripts/archive_e2e_test.py       # 54/54（内含 edge 重启恢复）
.venv/bin/python -I scripts/archive_crosssource_test.py  # 12/12
```

---

## 4. 实测结果（最终一次干净复跑，2026-12-07）

### 4.1 总览

| 套件 | 结果 | 耗时 |
| --- | --- | --- |
| 归档单元测试 `archive_unit_test.py` | **48/48 通过** | 秒级 |
| 切流冒烟 `smoke_test.py` | **74/74 通过** | 20.8s |
| 归档端到端 `archive_e2e_test.py` | **54/54 通过** | 59.4s |
| 跨源旧片下载 `archive_crosssource_test.py` | **12/12 通过** | ~40s |

### 4.2 8 段一组与资源释放（E2E 实测）

```
archive-00000001.ear: 8 段 (#1..#8)  631488B
archive-00000002.ear: 8 段 (#9..#16) 631488B
archive-00000003.ear: 8 段 (#17..#24) 631488B
[PASS] 第 1 个归档文件恰好包含 8 段（1..8）
[PASS] 已归档段的独立 TS 文件已删除（1..8 不在落盘目录） -- 剩余独立TS=['000009.ts'..'000013.ts']
[PASS] 已归档段全部释放出常驻内存（resident=未归档段总数）
[PASS] 常驻内存有界（≤ 窗口 + 组大小），不随直播时长线性增长
```

### 4.3 暂停不足组 → 恢复补齐（同一文件）

```
[PASS] 暂停期第二组以不足组落盘 -- archive-00000002.ear segment_count=5 (#9..#13)
[PASS] 恢复后第二组在同一文件补齐到 8 段（9..16）-- 文件名不变、segment_count=8
[PASS] 补齐重写后暂停期旧段字节/链接不变
[PASS] 归档数据文件数=2（每组一个，补齐不新增文件）
```

### 4.4 字节/ETag 不变与单段定长读

```
[PASS] 归档后 #1 原链接字节不变 / ETag 不变 / X-Edge-Storage=archive:archive-00000001.ear
单测：#N 只 read 该段长度（1880B），不整文件回读 -- read=1880B calls=1，seek=记录偏移
```

### 4.5 写盘失败 → 供片不中断 → 恢复补归档

```
[PASS] 故障期记录写失败次数与 last_error（可重复重试，failures≥2）
[PASS] 故障期归档文件数不增加、无 tmp/半归档文件残留
[PASS] 写失败期间先前归档段 #1 仍可下载且字节不变
[PASS] 故障期未归档段持续供片且重复下载一致（X-Edge-Storage=memory）
[PASS] 恢复后补归档成功（归档段数增长）、last_error 清除
```

### 4.6 跨源旧片下载

```
[PASS] 归档中同时存在 A 旧片与 B 旧片（A=64 段 B=2 段）
[PASS] 切换边界所在归档文件 archive-00000009.ear 横跨 A/B 两源（#65..#72）
[PASS] 已归档 A 旧片 #1 原链接下载、字节与 ETag 不变、x-source-id=a
[PASS] 已归档 B 旧片 #71 原链接可下载、来源标记 b、下载端点字节相同
```

### 4.7 边缘重启恢复（E2E 第 10 步真实 kill 进程）

```
[PASS] 重启后归档数据文件数保持不变
[PASS] 重启后归档段全部恢复且 sha256 不变
[PASS] 重启后旧片原链接可下载、字节与 ETag 不变（X-Edge-Storage=archive:）
[PASS] 重启后直播清单恢复最近三段；事件含 archive_recovered
```

### 4.8 开发中发现并修复的问题

1. **补齐不触发**：暂停期不足组落盘后，组内段已标记 `archived`，不再是归档候选，
   导致恢复出片后没有任何逻辑重写该组。修复：维护 `partial_groups`（已归档但未满
   的组），同组出现新退窗候选时用完整成员列表整体重写补齐。E2E 复现并验证修复。
2. **测试断言过严**：初版要求常驻内存 ≤ 窗口+1，实际上窗口外、尚未凑满一组的候选
   段也合法驻留内存；改为断言“resident 恒等于未归档段总数且 ≤ 窗口+组大小”这一
   真正的有界不变量。
3. **事件循环阻塞**：归档 `seek/read` 为同步文件 IO，路由改为 `asyncio.to_thread`
   在线程池读取，避免阻塞 0.25s tick 与其它请求。

---

## 5. 复现方式

```bash
# 有 Docker 的机器（推荐）
cd /workspace && docker compose up --build
# 浏览器 http://localhost:8080/ 右栏查看“④ 退窗分片归档”面板
curl -s localhost:8080/api/archive | python3 -m json.tool
curl -X POST localhost:8080/api/debug/archive-fault -H 'Content-Type: application/json' -d '{"enabled":true}'
curl -X POST localhost:8080/api/debug/archive-fault -H 'Content-Type: application/json' -d '{"enabled":false}'

# 本沙箱原生方式（与 Compose 同代码/端口/环境变量）
bash scripts/run-native.sh
.venv/bin/python -I scripts/archive_unit_test.py
.venv/bin/python -I scripts/archive_e2e_test.py
.venv/bin/python -I scripts/archive_crosssource_test.py
```

---

## 6. 未完成项 / 限制（如实说明）

1. **Docker Compose 未在本环境实际构建启动**：沙箱无 Docker 守护进程/socket/root，
   用户命名空间也不可用。已用与镜像内相同的 FastAPI/uvicorn 代码、锁定依赖和
   ffmpeg 命令，以三进程对齐 Compose 端口与环境变量完成全部实测；`docker-compose.yml`
   经 YAML 解析与键校验、Dockerfile 逐行审查。在有 Docker 的环境执行
   `docker compose up --build` 是首要核对项（归档目录位于已声明持久卷内，预期无需改代码）。
2. **归档为本地卷自定义容器格式**（`.ear`），不是对象存储/标准归档规范；定长头+
   索引的设计便于单段定长读与原子补齐，但跨系统消费需配套解析（读取逻辑全部集中在
   `edge/app/archive.py`，格式文档见该模块 docstring）。
3. **容量保留策略未做**：归档文件随直播时长线性增长，当前只保证“退窗即归档、内存
   有界、旧片可下载”，未实现 TTL/容量上限/分层到对象存储；长期运行需补保留策略。
4. **无鉴权/无 TLS**：内网值班工具定位，含 `/api/debug/archive-fault` 演练开关，
   暴露到生产网络前应加反向代理鉴权与访问控制。
5. **未做真实浏览器人工验收**：页面 JS 经 `node --check` 与 DOM id 接线核对，
   API/下载/归档语义由 188 项自动化断言覆盖（48+74+54+12）；本环境无浏览器，未截图确认面板视觉效果。
6. 本次按要求未执行 git commit；改动均在工作区，`.venv/`、`.run/`、`.data/`、
   `tools/`、`__pycache__` 已被 `.gitignore` 排除。各套件结构化结果与完整输出
   保存在 `.run/`（`archive-e2e-result.json`、`*-output.txt`）。
