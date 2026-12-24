# RAGFlow 解析管线运维手册（OPS Runbook）

> 资产战略(保全/使用/演化口径)见 `ASSET.md`(2026-09-18 定稿);本文只管运维操作。

> 适用：本项目 ragflow/ 目录下的 docker compose 部署（GPU 镜像 `ragflow-gpu:latest`）。
> 沉淀自 2026-09-05 ~ 09-11 全量 8720 篇解析实战，含全部踩坑复盘。

## 一、架构速查

| 组件 | 说明 |
|---|---|
| `ragflow-cpu` 容器 | 2 个 task_executor（`--workers=2`，2026-10-17 降档，推导见**铁律 10**）+ GPU OCR（onnxruntime-gpu，`OCR_GPU_MEM_LIMIT_MB=3072`） |
| Redis Stream `te.0.common` | 任务队列，consumer group `rag_flow_svr_task_broker` |
| MySQL `rag_flow` 库 | `document`（文档进度）/ `task`（12 页粒度子任务）——**监控以此为准** |
| 关键挂载 | `sitecustomize.py`（线程治理）、`patches/naive.py`（表格判向开关）、`patches/pdf_parser.py`（**P4** 逐框乱码误判，2026-10-17） |

## 二、监控口径（重要）

- **不要用「篇/小时」判断健康度**：265 页年报 = 23 个子任务 ≈ 1.5 小时，文档完成数是跳变式的。
- **正确口径**：任务表 `SELECT COUNT(*) FROM task WHERE progress>=1 AND update_time > (NOW()-1h)`，
  健康值 ≈ 150~290 任务/小时（16 核）/ 更高（32 核）。
- **完成数下降 ≠ 文档丢失**：先查队列 lag（见下），再查是否有任务重试。

## 三、日常操作

### 查看进度
```bash
docker exec ragflow-mysql-1 sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" rag_flow -N -e \
  "SELECT SUM(progress>=1), SUM(progress BETWEEN 0.001 AND 0.999), SUM(progress=-1) FROM document;"'
```

### 查看队列积压
```bash
RPW=$(grep '^REDIS_PASSWORD=' ragflow/.env | cut -d= -f2)
docker exec ragflow-redis-1 redis-cli -a "$RPW" --no-auth-warning -n 1 \
  XINFO GROUPS te.0.common   # 看 lag(未投递) 和 pending(在途)
```

### CPU 配额切换（16 ↔ 32 核）
改 `docker-compose.override.yml` 里 `deploy.resources.limits.cpus`，然后：
```bash
cd ragflow && docker compose up -d ragflow-cpu
```
验证：`docker exec ragflow-ragflow-cpu-1 cat /sys/fs/cgroup/cpu.max`（1600000=16核 / 3200000=32核）

### 重触发失败/卡住的单篇文档（已验证有效）
用 API `POST /api/v1/datasets/{kb_id}/documents/parse`，body `{"document_ids": [...]}`。

## 四、铁律（踩过坑的红线）

### 1. 更新容器用 restart，不要轻易重建
`docker compose up -d` 重建容器 → 执行器 consumer 名变化 → **旧 pending 任务变孤儿**
（RAGFlow 无 XCLAIM 认领机制，孤儿任务会停摆数小时）。
- 配置没变：`docker restart ragflow-ragflow-cpu-1` ✅
- 必须重建（改了 compose）：重建后**立即检查 pending 任务是否被新执行器接手**
  （看 executor 日志有无 `-----run refactor-ed task executor` 持续输出）。

### 2. 绝不销毁 consumer group（除非配合 SETID）
`XGROUP DESTROY` 后 RAGFlow 会以 id=0 重建组 → **从头重放全部历史消息（2 万+条）**，
每条触发已完成文档重置，完成数反复震荡（实测 8708↔8718 摆了 20 分钟）。
若万不得已销毁了，必须**立即**把读取位置跳到流末尾：
```bash
TAIL=$(redis-cli ... XINFO STREAM te.0.common | grep -A1 last-generated-id | tail -1)
redis-cli ... XGROUP SETID te.0.common rag_flow_svr_task_broker "$TAIL"
```

### 3. 改配置必须验行为，不能只看 env
实例：`TABLE_AUTO_ROTATE=false` 设置后 naive 解析路径仍跑 4 角度表格判向——
vendored 代码多条调用路径，`rag/app/naive.py` 硬编码绕过了开关（已打补丁挂载）。
验证方式：看执行器日志里对应行为是否消失（如 `Best table orientation` 归零）。

### 4. 长任务期间关注线程池
引入 GPU 栈（torch/cv2/OpenBLAS）后各按 32 核开线程池会互相踩踏（负载 150+/32核）。
已由 `sitecustomize.py` + `*_NUM_THREADS=4` 环境变量治理，勿移除挂载。

### 5. GPU 必须验「真在用」，**绝不能看日志**（2026-09-22 踩）
`deepdoc/vision/ocr.py` 是**先打日志、再建 session**：
```python
logging.info(f"load_model ... uses GPU (device 0, ...)")   # ← 先写日志
sess = ort.InferenceSession(..., providers=["CUDAExecutionProvider"], ...)  # ← 这里才可能失败
```
而 onnxruntime 在 provider 初始化失败时**静默回退 CPUExecutionProvider**。
所以日志满篇 `uses GPU` 完全可以同时是"全部跑在 CPU 上"。

**本次事故**：`docker-compose.override.yml` 里
`OCR_ARENA_EXTEND_STRATEGY=kNextPowerTwo`（少一个 "Of"），
ORT 认的是 `kNextPowerOfTwo` → 报
`Parse Failed to parse provider option "arena_extend_strategy"` → 静默回退 CPU。
后果：16 核被 OCR/布局吃满、解析仅 **1.35 篇/分钟**，而 49GB 的 RTX 6000 Ada 全程闲置
（修复后 36.7 篇/分钟，峰值 78，**约 27~33 倍**）。

**权威验收判据（两条都要）**：
```bash
# ① 执行器宿主 PID 是否出现在 nvidia-smi —— 外部可观测事实
docker top ragflow-ragflow-cpu-1 -eo pid,cmd | grep task_executor | awk '{print $1}' | sort > /tmp/e
nvidia-smi --query-compute-apps=pid --format=csv,noheader | tr -d ' ' | sort > /tmp/g
comm -12 /tmp/e /tmp/g | wc -l          # 应 = 6
# ② 模型 session 实际 provider
docker exec ragflow-ragflow-cpu-1 /ragflow/.venv/bin/python3 -c \
 "import sys;sys.path.insert(0,'/ragflow');from deepdoc.vision import ocr;print(ocr.load_model('/ragflow/rag/res/deepdoc','det')[0].get_providers())"
```
一键版：`python scripts/ragflow_preflight.py`（不通过直接退 1，别带病入库）。

### 6. 挂进容器的配置文件必须 `chmod 644`（2026-09-22 踩）
`mysql_conf/p3_tuning.cnf` 落盘为 `600` 时，MySQL 以 `mysql` 用户运行**读不到就静默跳过整份配置** ——
重启后 `SHOW VARIABLES` 全是默认值，改了个寂寞。
```bash
chmod 644 ragflow/mysql_conf/*.cnf     # 新增/覆盖配置后必做
```
铁律 3 的延伸：**验证一律以行为/运行时变量为准**（`SHOW VARIABLES`、`get_providers()`），
不以"我改过文件"为准。

### 7. 容器**重建**后必须复位孤儿任务（铁律 1 的可执行版）

**2026-09-30 起改用一键工具**（把下面这些坑全固化成有序的就绪门）：
```bash
python scripts/ragflow_parse_recover.py            # 只诊断(默认)
python scripts/ragflow_parse_recover.py --apply    # 执行恢复 + 验收
```
它依次过五道门：**门0** 等 API 就绪（轮询到 `code=0`）→ **门1** 等执行器起满
（`task_executor` 数 == compose 的 `--workers`）→ **门2** 陈旧消息判定 + `XGROUP SETID`
（按铁律 2，**绝不销毁组**）→ **门3** 重触发**全部** `progress<1`（孤儿 + 未入队 + **失败**）
→ **门4** 验收（GPU 计算进程数 / 显存 free ≥ 红线 / arena 报错 0 / 失败文档 0 /
无 `is unknown` 空转 / **任务进度和**在涨）。硬故障退 1。

**为什么不能用 `reset_stuck_parse.py` 代替**（三条都是实测）：
1. 它在容器重建后**立刻**跑会全部 POST 失败，却照样打印「合计重触发 0 篇」看着像成功
   —— 实测 **API 需 ~35s 才就绪**（门0 就是为此存在）；
2. 判据只认 `run='1'`，**漏掉** `progress=0`（未入队）与 `progress=-1`（失败）两类；
3. 不清 Redis 流里的陈旧消息 —— 多次重触发后执行器空转刷
   `collect task <id> is unknown`（实测 **16530 条 / 480 条每分钟 → 白等 34 分钟**）。

**门4 的两个判据坑**（都踩过，已修在工具里）：
- **不能用「完成任务数」判推进**：剩下的若是 85MB ESG / 76MB 年报这类巨型 PDF，
  单个 12 页任务要跑好几分钟，60s 窗口内 Δ完成数=0，但 GPU 利用率 94%、功耗 155W
  明明在满负荷算 → 会**误报停摆**。改用 `SUM(task.progress)`（能捕捉部分推进）。
- **不能在重建后立刻验 GPU 进程数**：ONNX **首次推理才分配显存**，刚起时必然 0/N。
  工具内置暖机等待（≤240s，轮询到执行器真上 GPU 才判）。

**判定停摆的外部特征**（手工排查时用）：容器瞬时 CPU 掉到个位数、GPU 功耗降到 ~25W、
`docker logs --since 2m` 为 0 条、`nvidia-smi` 里计算进程数 0。
2026-09-22 实测 775 篇卡死 100 分钟即由此造成；复位后 CPU 0.6%→630%、GPU 25W→153W 立即恢复。

**更省事的做法**：`ragflow_ingest_monitor.py` 已内置**孤儿自愈**（见下）——
停摆连续 ≥2 轮无进展时自动重触发，不必手工介入。
⚠ 但它的停摆判据同样基于 `update_time`/完成数，巨型 PDF 场景可能误判，
以 `ragflow_parse_recover.py` 的门4 口径为准。

### 8. 升级 RAGFlow 镜像前，**必须重打补丁**（2026-09-22 立规）
`docker-compose.override.yml` 里有三个**整文件挂载**的补丁，它们都是按
**当前镜像 `infiniflow/ragflow:v0.27.0` 提取的原文件**改一行/一段得到的：

| 挂载 | 覆盖 | 改动 |
|---|---|---|
| `patches/misc_utils.py` | `/ragflow/common/misc_utils.py` | `pip_install_torch()` 去掉热路径 pip install |
| `patches/file_service.py` | `/ragflow/api/db/services/file_service.py` | 3 处 `delete_by_id` → 直连 DELETE（**P3 上传阻塞的修复**） |
| `patches/naive.py` | `/ragflow/rag/app/naive.py` | 表格判向开关（2026-09-11） |
| `patches/pdf_parser.py` | `/ragflow/deepdoc/parser/pdf_parser.py` | **P4（2026-10-17）** 逐框乱码判据 `min_chars` 5→20，详见下 |

### P4：`pdf_parser.py` 逐框乱码误判（2026-10-17）

**病灶**：`_is_garbled_by_font_encoding(page_chars, min_chars=20)` 的默认阈值是 20，
页级调用点（line ~1649）一直用默认值、从未误报；但**逐框**调用点（原 line 845）
把它硬降到 `min_chars=5`。判据是三个**比例**（`subset_ratio>=0.3` 且 `cjk_ratio<0.05`
且 `punct_ratio>0.4`）：在 5~9 个字符的框上，`cjk_ratio<0.05` 等价于「一个 CJK 都没有」，
而中文 PDF 字体几乎总是 subset 嵌入（`subset_ratio` 那关恒真）——
于是**纯数字/百分比的财务表格单元必然被误判成乱码**，接着执行 `b["text"]=""`
丢弃已正确抽取的文本、改走逐框 OCR。

**实测取证**（容器内用 RAGFlow 自己的 pdfplumber + `RAGFlowPdfParser` 跑真实 box 粒度；
宿主侧 pymupdf 复现**无效**——它报的 font 名不带 subset 前缀、且 venv 无 pdfplumber）：
样本 = `企业库_01164` 的 `年报__2026-04-27_2025年度報告.pdf`（246 页）

```
min_chars=5  → 触发 47 次逐框 OCR 回退      min_chars=20 → 触发 0 次
被判的 47 框 100% 是「0 个 CJK 且 <20 字符」,原文:
  '(1,394) ' '(6,733) ' '(3,538) ' '(8,952)'    ← 会计负数(括号表示)
  '56.29% (L)' '6.28% (P)'                      ← 持股百分比
  字体 UYXBEE+HelveticaNeueLTStd-Bd / IDERSC+HelveticaNeueLTStd-Lt
```

**补丁只改 1 行**：逐框阈值 5 → 20，即对齐到该函数自身默认值、也就是页级路径
一直在用的口径，**不是自创阈值**。

**部署后实测收益**（重解析同一文档，chunk 数前后完全一致 ⇒ 内容零损失）：

| 文档 | 补丁前 | 补丁后 | 提速 |
|---|---|---|---|
| `年报__2026-04-27_2025年度報告.pdf`（01164，246页） | 1601 s / chunk 435 | **74 s** / chunk 435 | **21.6×** |
| `01_公告__2025-02-04_全球發售.pdf`（01364，18.6MB） | 6307 s / chunk 1133 | **138 s** / chunk 1133 | **45.7×** |

新代次容器 garbled 回退由数十次/份降到累计 **2 次**，`bfc_arena` **0 条**。
五道门验收全绿（GPU 计算进程 2/2、free 37290 MiB、arena 0、失败 0、`is unknown` 0）。

**这不是数据纠错**：抽验入库 chunk，`56.29% (L)` 与 `4,278,695,652 (L)` 完整正确、
表格结构在 —— 误判路径的 OCR 结果本身是对的，只是白烧算力和 arena。
故本补丁是**性能/稳定性**修复，无召回回归风险。

**与显存方案无关**：本次未动 `--workers` / `OCR_GPU_MEM_LIMIT_MB` /
`OCR_ARENA_EXTEND_STRATEGY` / `cpus`（改前改后逐项比对一致）。
但它**降低了 arena 打穿概率**——打穿正发生在逐框 OCR 的卷积分配（`p2o.Conv.0/2`）上，
是 2026-10-16~17 那次 54 篇 `progress=-1` 的压力来源之一。

**风险**：整文件挂载意味着**容器里跑的永远是宿主这份旧文件**。升级镜像后，
新版 RAGFlow 的这些文件若有任何改动（新函数、签名变化、修 bug），都会被旧文件
**静默覆盖** —— 表现为"升级后某些功能莫名回退"。

**升级流程**：
```bash
# 1) 拉新镜像并起容器后，先把新版原文件取出来
docker cp ragflow-ragflow-cpu-1:/ragflow/common/misc_utils.py /tmp/new_misc_utils.py
docker cp ragflow-ragflow-cpu-1:/ragflow/api/db/services/file_service.py /tmp/new_file_service.py
# 2) 用 diff 看新版与旧补丁的差异，把我们的改动**重新应用到新版上**
diff /tmp/new_misc_utils.py ragflow/patches/misc_utils.py
diff /tmp/new_file_service.py ragflow/patches/file_service.py
# 3) 覆盖 patches/ 后再重建容器，并用体检器验收
python scripts/ragflow_preflight.py        # 含 P1/P3 补丁挂载检查
```
体检器已内置补丁在位检查（`file_service.py` 3 处标记、`misc_utils.py` 的 pip 热路径标记），
**升级后不跑体检就直接入库是危险的**。



```
完成数不动 / 下降
 ├─ 执行器日志还在滚动？ → 否：ps aux 查进程；容器重启过？查孤儿任务
 │    └─ **速率恒为 0 + 队列空 + 容器 CPU 个位数 + GPU 功耗 ~25W**（2026-09-22 实测特征）
 │         → 判定**孤儿任务**（容器重建换掉 consumer 名，旧任务无人接手）
 │         → 修：`python scripts/reset_stuck_parse.py --apply --stale-min 0`
 │              或直接跑监控 `ragflow_ingest_monitor.py`（已内置孤儿自愈）
 │         注意：**别用 "update_time 过旧" 判孤儿**，API 会周期性刷新它。
 ├─ 队列 lag>0 且不降？  → 执行器卡死，docker restart（保 consumer 身份）
 ├─ 队列 lag=0 pending=N 长时间不变？ → 任务失败循环，查 task.progress_msg 尾部
 │    └─ 单篇失败：API reparse 重触发
 ├─ 完成数震荡（涨了又跌）？ → 十有八九在重放历史流，XINFO GROUPS 看 lag，
 │    lag 巨大 → 按铁律 2 的 SETID 截断
 └─ 解析**特别慢但没停**？ → 先查 GPU 是否**真在用**（铁律 5，别信日志）：
      `python scripts/ragflow_preflight.py`
      本次实测元凶是 arena 枚举拼写错误 → 静默回退 CPU → 慢 27 倍。
 └─ 改了挂载的补丁/配置但"没生效"？ → 见铁律 9（文件 bind-mount 钉 inode）
```

### 9. 改**被挂载的文件**后必须重启容器 —— 否则容器仍看旧 inode（2026-09-22 实测踩到）
Docker 的**文件级** bind-mount 在容器启动时**钉住 inode**。若在宿主用"写新文件再替换"的
方式修改被挂载的文件（inode 变了），**容器里看到的仍是最初那份旧内容** ——
`docker exec cat` 会显示旧版，你的改动仿佛"没生效"，极难察觉。

实测：改 `ragflow/sitecustomize.py`（线程数 4 → 改为从 env 读 3）后，容器内
`torch.get_num_threads()` 仍是 4；inode 对比：
```
宿主 30293633   容器内 30808653   ← 不是一个 inode
```
`docker restart ragflow-ragflow-cpu-1`（重新解析挂载路径）后立刻变为 3。

**受影响的挂载**（同属这一类，改完必须重启/重建）：
`patches/naive.py` · `patches/misc_utils.py` · `patches/file_service.py` ·
`sitecustomize.py` · `service_conf.yaml.template` · `entrypoint.sh`；
`mysql_conf/*.cnf` 是目录挂载（不受 inode 影响），但改后仍需 `docker compose restart mysql`。

**两种正确姿势**：
```bash
# ① 原地覆盖，保留 inode —— 想免重启时用（编辑器/写新文件再 mv 都会换 inode，✗）
cat new_content.py > ragflow/patches/file_service.py
# ② 更稳：改完就重启（按铁律 1 优先 restart 而非 recreate），再用体检器验收
docker restart ragflow-ragflow-cpu-1
python scripts/ragflow_preflight.py     # 含 P1/P3 补丁在位检查
```


### 10. 加并发前必须先算**显存预算**，且**不能靠调低 arena cap 换并发**（2026-09-24 实测立规）

用户口径：**GPU 必须保留 ≥10GB 安全冗余，且优先稳定而非吞吐**。据此定档 **`--workers=5` / `OCR_GPU_MEM_LIMIT_MB=2048` / `cpus: 24` / 每 worker 2 线程**。

**两个方向都会炸，且炸法不同**（同一天各踩一次）：

| 试法 | 结果 | 报错特征 | 后果 |
|---|---|---|---|
| 12 执行器 @cap2048 | **全局显存打爆** | `bfc_arena.cc:359 Failed to allocate memory for requested buffer of size 56279040`；`memory.free` 掉到 **20MiB** | OCR 失败 |
| 8 执行器 @cap**1536** | 全局很宽裕（free 18.3GB），但**每进程 arena 被耗尽** | `Available memory of **0** is smaller than requested bytes of 8352256` | **静默打挂 4 篇文档**（`document.progress=-1`，不看日志发现不了） |

第二条尤其阴险：**全局显存富余 ≠ 单进程能分配**。`OCR_GPU_MEM_LIMIT_MB` 是 BFCArena 的**每进程**上限，
调低它不会给别的进程让出空间，只会让本进程的 OCR 在大页面上直接失败。
→ **cap 不得低于 2048**；要加并发只能减执行器数或换更大显存的卡。

**⚠ 也别指望用 `OCR_ARENA_EXTEND_STRATEGY=kSameAsRequested` 省显存换并发（2026-09-30 实测否决）**

想法很自然：`kNextPowerOfTwo` 把每次 arena 扩容**向上取整到 2 的幂**（浪费显存），
换成按需精确分配就能省下来多塞执行器。实测**确实省了 ~9%**（单执行器 3724 → 3474 MiB），
一度算出「6 执行器 free 11152 MiB ✅」，于是上线 —— 然后**打挂 5 篇年报**：
```
[E:onnxruntime sequential_executor.cc:572] Non-zero status code returned while running
  FusedMatMul node. Name:'p2o.MatMul.24/MatmulTransposeFusion/'
  bfc_arena.cc:359 Available memory of 12410368 is smaller than requested bytes of 85800960
                                        ↑ 只剩 12MB            ↑ 需要单块 85.8MB 连续显存
```
**根因**：大页面 OCR 的 `FusedMatMul`/`Conv` 节点要**单块 85~93MB 连续显存**。
`kSameAsRequested` 不预留增长空间，arena 里全是贴合小分配的碎片，凑不出大块 → 失败。
`kNextPowerOfTwo` 的"浪费"**正是为大块连续分配预留余量**，不是可以省掉的开销。
受害文档：企业库_000408 藏格矿业 2024/2025 年报 ×2、`年报__000408_*` ×2、
企业库_002352 顺丰控股 2024 年报（全部 `progress=-1`，已重解析恢复）。
⇒ **已回退 `kNextPowerOfTwo` + `--workers=5`**。省显存只有两条路：降 cap（≤1536 已证会打挂）
或减执行器数，**没有第三条**。

**⚠ 2026-10-17 再修正：原预算漏算了两个后来常驻的邻居，且 cap=2048 对大型年报已被实测打穿。**

原预算式 `49140 − 10240(冗余) − 3224(TEI) − 3928(基底) = 31748` **只考虑了 ragflow 自己的组件**，
没算同一张卡上后来常驻的 `bge-m3` 3482 MiB 与 `qwen3-embed`(8010) 9248 MiB —— 合计 **12730 MiB**。
补上后执行器真实可用额度只有 `31748 − 12730 = **19018 MiB**`，而不是 31748。
这就是「定档 5 个」→ 实际已降到 3 个 → 今天仍打挂文档的原因：**预算分母一直是错的**。

cap=2048 打穿的实测证据（10-17 09:20–10:05，解析 7~24MB 港股年报/招股书时）：

```
bfc_arena 错误 987 条（判据要求 0）   Cancelled all tasks 384 篇
document.progress<0：13 → 52 → 54（约 2.3 篇/分钟持续恶化）
Available memory of 1048576 is smaller than requested bytes of 3686656   ×211
Available memory of 0        is smaller than requested bytes of 1966336   ×163
Available memory of 1048576 is smaller than requested bytes of 4941312   ×127
```

受害文档**全部**是 7~24MB 大 PDF（年报/业绩公告/招股书/聆讯后资料集），且**全部死在
`Page(1~12)` 第一个 OCR 块** —— 与本文上面「8 执行器 @cap1536」那一行同构：
**每进程 arena 耗尽，不是全局显存打爆**（当时全局 free 还有 17.9GB）。

> 两个必须排除的误判方向（本次都实测排除了，别再走一遍）：
> - **不是** 上面 2026-10-08 那条代理停摆：容器内 `curl api.deepseek.com` 返 `401 / 0.1s`，连通正常。
> - **不是** vLLM(qwen3-14b) 抢显存：07:20–07:40 与 08:55–09:15 两个 vLLM 尝试窗内
>   arena 错误均为 **0**，831 条全部集中在 09:20–10:05。

⇒ **定档改为 `--workers=2` / `OCR_GPU_MEM_LIMIT_MB=3072`**（依本条铁律「cap 不得低于 2048、
省显存只能减执行器数」，加 cap 必须与减执行器配套）。
验算：2 × ~6.6GB(cap3072 真实成本) = 13.2GB < 19018 MiB ✓ 重新满足 ≥10GB 冗余；
　　　3 × ~6.6GB = 19.8GB > 19018 ✗ —— 所以**不能只加 cap 不减执行器**。
验收（10-17 10:57）：完成 25158→25174、在飞 287→238 持续排空、失败 **0**、arena **0**、
`is unknown` **0**、Δ进度 +3.25/15s、free **24630 MiB**；`ragflow_parse_recover.py --fast` 门4 全绿。

**⚠ 改了 compose 必须重建，重建后恢复不是一步 —— 只能用 `scripts/ragflow_parse_recover.py --apply`。**
本次实测踩到它的**门 2 判据偏弱**（已于同日修）：原判据 `stale = lag > max(50, todo*3)`，
而陈旧消息是**叠加**在真实消息之上的（`lag ≈ todo + stale`），两者同量级时永远判不出来。
实测 lag=4286 / todo=2714（比值 1.58）被判「无明显陈旧消息」，而同期 `is unknown` 已
**120 条/分钟**、近 10 分钟完成任务数 **0**、90 秒 Δ进度和 **+0.00**（完全停摆）。
误信它而重复 `--apply`，门3 每次又追加 287 篇消息，**lag 2077 → 4286 → 6664，越修越糟**。
现已把门4 早就有的 `log_count(r"is unknown")` 提为门2 的**主判据**（阈值 30 条/3 分钟）。
> 教训：判定「流里有没有陈旧消息」，**直接量执行器的 `is unknown` 速率**，
> 不要用 lag/todo 比值反推。抽验方法：取几个 unknown 的 task id 查 `task` 表，
> 返回 0 行即确证（本次抽 3 个全为 0 行）。



**显存预算必须用「`memory.used` 总占用」口径，绝不能用进程表相加**（本次最大的误判来源）：

`nvidia-smi --query-compute-apps` 的进程表**按 PID namespace 过滤** —— 从 ragflow 容器里
只看得到自己的 6~7 个 `python3`，TEI 的两个 `text-embeddings-router` 要进各自容器才看得到。
把三者相加会比 `memory.used` **少 13~14GB**：

| 场景 | 可见进程合计 | `memory.used` | **无法归属** |
|---|---|---|---|
| 空闲（执行器未加载模型） | TEI 3224 MiB | 7152 MiB | ~3.9GB |
| 6 执行器稳态（cap2048） | 16104 + 3224 = 19.3GB | 29545~34086 MiB | **~13GB** |
| 7 执行器稳态（cap2560） | 25970 + 3224 = 29.2GB | 42433 MiB | **~13.2GB** |
| 12 执行器高峰（cap2048） | 30744 + 3224 = 34.0GB | **48482 MiB** | **~14.5GB** |

这 13~14GB 是驱动/CUDA 上下文/碎片开销，**只在解析活跃时出现**（空闲时仅 ~3.9GB），
且**与执行器数量基本无关**（6/7/12 个都是 13~14.5GB）。
⚠️ 别像我一样先把它误判成"TEI 随并发膨胀"——TEI 实测**恒定** 1628+1596=3224MiB，从头到尾没变过。

**预算公式**（48GB 卡 = 49140 MiB）：

⚠️ **2026-09-30 修正:必须用「每执行器**真实**成本」,不能用 nvidia-smi 进程表的可见值。**
nvidia-smi 的 per-process 记账对**持有多个 CUDA 上下文的进程会少报**,实测差额约 1.9GB/执行器:
```
空闲(执行器未加载模型)   : 总占用  7152 MiB = TEI 3224 + 基底 3928
5 执行器稳态(cap2048)  : 总占用 35652 MiB = 可见执行器 18508 + TEI 3224 + **不可归属 13920**
  → 不可归属随执行器数增长(3928 → 13920,即 +9992 / 5 个 ≈ **1.95GB 每个**)
  → 每执行器**真实**成本 = 可见 3.7GB + 不可见 1.95GB ≈ **5.6GB**
  验算:5 × 5.6 + TEI 3.2 + 基底 3.9 = 35.1GB ≈ 实测 34.8GB ✅
     12 × 5.6 + 7.1 = 74GB ≫ 48GB → 与"12 执行器 free 只剩 20MiB"的实测一致 ✅
```
（TEI 经核实**恒定** 3224 MiB 且各只有 1 个 `text-embeddings-router` 进程,**不随负载膨胀** ——
  我一度以为它涨到 17GB,那是把"不可归属"错记到 TEI 头上了。）

```
执行器可用 = 49140 − 10240(≥10GB 冗余) − 3224(TEI) − 3928(基底) ≈ 31748 MiB
每执行器真实成本 ≈ 5734 MiB(可见 3.7GB + 不可见 1.95GB)
→ 31748 / 5734 = 5.5  ⇒ **5 个是这张卡在 ≥10GB 冗余下的执行器上限**
   6 个 → 6×5.6 + 7.1 = 40.7GB → free 7.3GB ❌ 破红线
```

**⚠ 别指望把 OCR 卸载到独立 `deepdoc` 服务来腾显存（2026-09-30 查证不可行）**：
compose 里确有 `deepdoc` 服务(profile 未启用),但
① `Dockerfile_deepdoc_oss` **本部署里根本不存在**、`deepdoc_oss:latest` 镜像未构建;
② `.env` 注明该镜像 **CPU-only** —— OCR 回 CPU 就是铁律 5 那次 27~33 倍降速的场景;
③ `DEEPDOC_URL` 在代码里**只被 `deepdoc/vision/layout_recognizer.py` 读取**,
   即只卸载版面识别(DLA),OCR/TSR 主体仍留在执行器内 —— 省不下多少显存。
三条任何一条都足以否决,合起来这条路是死的。

**⚠ 不可归属开销会随负载爬升约 15 分钟才到平台 —— 显存必须在稳态测，不能重启后立刻测**
（本次踩到：6 执行器刚重启时 free 14417MiB 看着达标，连续采样 6 分钟后稳定在
**9676~9852MiB**，因为不可归属开销从 13GB 爬到 17.6GB 后停住。据此判定 6 执行器不达标。）

**四档实测对照**（都用 `memory.used` 总占用口径、**稳态**值）：

| 配置 | 稳态 free | ≥10GB? | 产能 |
|---|---|---|---|
| 6 执行器 / cap**4096**（改配置前的原基线） | **7482 MiB** | ❌ **本来就不达标** | 14.2 篇/分 |
| 7 执行器 / cap2560 | **6069 MiB** | ❌ | 30.0 篇/分、4380 任务/时 |
| 6 执行器 / cap2048 | **9676~9852 MiB** | ❌ 差 4% | 20.8 篇/分、3840 任务/时 |
| **5 执行器 / cap2048 / 24 核（定档）** | **12327~15399 MiB** | ✅ | **20~27 篇/分、~3500 任务/时** |

⇒ **提速主要靠 CPU 配额 16→24 核 + cap 4096→2048 腾出冗余**，不是靠加执行器。
5 执行器比原基线（6@cap4096）快约 **1.7 倍**，冗余从 7.5GB 提到 **12~15GB**；
比 6 执行器只慢约 9%，却把冗余从「差 4% 不达标」变成「稳定达标」。
用户口径是**优先稳定而非吞吐**，故取 5。

**改完必须验的三件事**（缺一不可）：
```bash
# ① 全局冗余 ≥10GB
docker exec ragflow-ragflow-cpu-1 nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader
# ② 单进程没打穿 arena（必须 0 条；有输出说明 cap 太小）
docker logs --since 10m ragflow-ragflow-cpu-1 2>&1 | grep -icE "bfc_arena|Available memory of 0"
# ③ 没有静默失败文档（必须 0）
docker exec ragflow-mysql-1 sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" rag_flow -N -B \
  -e "SELECT COUNT(*) FROM document WHERE progress<0"'
```

**重建容器后必做**（铁律 1+7 的合并版，本次实测流程）：
```bash
cd ragflow && docker compose up -d ragflow-cpu      # 改 compose 只能重建
# 重建会让旧 pending 变孤儿，且两次重触发会在流里留下大量陈旧消息
# （执行器空转刷 `collect task <id> is unknown`，实测 16530 条 / 480 条每分钟 → 要空转 34 分钟）
TAIL=$(docker exec ragflow-redis-1 redis-cli -a "$RPW" --no-auth-warning -n 1 \
       XINFO STREAM te.0.common | grep -A1 last-generated-id | tail -1)
docker exec ragflow-redis-1 redis-cli -a "$RPW" --no-auth-warning -n 1 \
       XGROUP SETID te.0.common rag_flow_svr_task_broker "$TAIL"   # 按铁律 2 跳到流末尾
python scripts/reset_stuck_parse.py --apply --stale-min 0          # 再复位孤儿
```
判定恢复的硬指标：`is unknown` 归 0、`run refactor-ed task executor` 持续增长、
GPU 计算进程数 = workers 数、功耗从 ~17W（停摆）回到 110~160W。

**2026-09-24 定档后的实测产能**（**5 执行器** / 24 核 / cap2048 / 每 worker 2 线程）：
**~3500 任务/小时**（连续 50 分钟看护，逐 60~90s 采样，区间 2880~4980）、
文档 **20~27 篇/分钟**、GPU 功耗 75~202W（突发式）、`memory.free` **12327~15399 MiB**、
arena 报错 0、失败文档 0、`is unknown` 0、**停摆自愈 0 次**。
体检 5/5 全绿，且 `执行器进程在 GPU 上: 5/5`（空闲时这项会是 0/N 的软告警，属正常 ——
ONNX 首次推理才分配显存）。
全程零人工干预跑完 19435 篇文档 / 47852 个任务（`progress=1` 全覆盖，失败 0）。

瓶颈仍是**每 chunk 两次远端 LLM 往返**（`auto_keywords` + `auto_questions`），不是算力：
4 分钟窗口 async_chat 4941 次（关键词 2472 + 问题 2486 + RAPTOR 135），
而容器 CPU 只用 4~8 核 / 24 核配额。**再想提速只能减 LLM 调用量或换本地小模型，加机器没用。**
（用户 2026-09-24 明确**不关** `auto_questions`/`auto_keywords`，故这条路径暂封。）

**⚠ 别再去调「LLM 并发」——它已经是无上限的**（2026-09-30 查源码确认）：
`rag/svr/task_executor_refactor/chunk_post_processor.py` 用
```python
tasks = [asyncio.create_task(doc_keyword_extraction(...)) for doc in docs]
await asyncio.gather(*tasks)          # ← 无 Semaphore、无并发上限
```
即**一个任务内的所有 chunk 同时发起 LLM 调用**（日志实测「Keywords generation 63 chunks
completed in 9.04s」= 63 个并发请求）。5 执行器 × 数十 chunk ≈ 数百并发已在打 DeepSeek。
所以：
- **加"LLM 并发"无处可加**（已经没有闸）；
- **吞吐只随执行器数线性增长**（实测 5 个 → ~3500 任务/时，7 个 → ~4380）；
- 而执行器数被显存卡在 5（见上「预算公式」，每个真实成本 5.6GB）。

**⇒ 结论(2026-09-30 定论)：在「不换模型 + 不关 auto_keywords/auto_questions +
GPU 保留 ≥10GB」这三个约束下，本机 ~3500 任务/小时就是天花板。**
三条约束任意放开一条都能继续提速：放宽显存冗余到 5GB → 可上 6~7 执行器(+20~40%)；
关 auto_questions → LLM 调用减半(+80%)；换本地小模型跑关键词/问题 → +3~5x。
（用户口径：前两条不动、模型不换，故**维持现状**，不要再提这三条。）

**唯一还能白拿的是"减少无效解析"**：跨库同内容副本会被各解析一次
（实测一份国泰海通行业研报在 **12 个库**里各解析一遍）。这是检索架构的**有意冗余**
（`_query_scoped` 主库单查 + 低分才回退副库，删了会让企业域检索丢行业证据，
见 2026-09-24 结论），**不能删**；但如果某天改成真·多库并查 + 结果去重，
就能省下这部分重复解析 —— 那是架构变更，不是调参。



### 11. 宿主代理(clash/TUN)开启会掐断容器外网 —— LLM 调用静默挂起（2026-10-08 实测立规）

**现象**：执行器 13:08 起全部静默（CPU 1%、GPU 空转 22W、无新任务消费），LiteLLM 调
api.deepseek.com 发出后永不返回；doc 完成数冻结数小时。
**排查口诀**：容器内 `python3 -c "import requests;requests.get('https://api.deepseek.com',timeout=8)"`
—— 连接超时 = 出网被断。宿主直连 401 正常、容器直连超时 → **docker 桥接出口被宿主代理 TUN 劫持**，
不是 RAGFlow 的问题（同窗口容器还出现过一次 ExitCode 0 的外部干净重启，疑似同一开关所触发）。
**修复（已固化进 `docker-compose.override.yml` 的 ragflow-cpu environment）**：
```yaml
- HTTP_PROXY=http://192.168.48.1:7890        # 必须用 docker 网关 IP;127.0.0.1 在容器内指容器自身
- HTTPS_PROXY=http://192.168.48.1:7890
- NO_PROXY=localhost,127.0.0.1,es01,mysql,redis,minio,tei,tei-gpu,tei-rerank-proxy,tei-reranker,host.docker.internal,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12
```
**两个血泪教训**：
1. **NO_PROXY 必须覆盖内网全部服务名**。embedding 的 base_url 是 `http://${TEI_HOST}:80`
   = `http://tei:80`（service_conf.yaml.template,TEI_HOST=tei）—— 我第一版只写了
   `tei-gpu`（容器名）没写 `tei`（实际解析出的主机名），embedding 请求被送进 clash 回
   非法响应 → `'str' object has no attribute 'data'` → **558 篇批量转失败**。验证方式：
   容器内直打 `requests.post('http://tei/v1/embeddings', json={'input':['t'],'model':'Qwen/Qwen3-Embedding-0.6B'})`
   必须回 OpenAI 格式 200。
2. **改 NO_PROXY/PROXY 是改 env → 必须 `docker compose up -d ragflow-cpu` 重建**（铁律 1+7），
   重建后跑 `ragflow_parse_recover.py --apply`。

**反复重触发的代价（2026-10-08 补充铁律 7）**：每次 re-parse 删旧任务行建新任务并入队，
流里**旧消息仍在**且指向已删除的任务 → 执行器刷 `collect task ... is unknown` 空转，
**队尾的有效新消息被饿死**（实测连续 4 轮恢复后空转 10 分钟才燃尽）。铁律：
- 停摆排查时**先诊断后触发**，一次恢复未过验收就再触发会让情况更糟；
- 正确顺序永远是：`SETID 跳流尾 → (等空转归零) → 单次 recover --apply`；
- 空转计数：`docker logs --since 2m ragflow-ragflow-cpu-1 | grep -c 'is unknown'`，必须为 0 再触发。

**监控/SQL 口径坑（2026-10-08 补充铁律 2 的"监控口径"）**：
- `task.update_time` 是 **epoch 毫秒 BIGINT**，`WHERE update_time > NOW() - INTERVAL 5 MINUTE`
  永远查不出东西（类型不匹配），`UNIX_TIMESTAMP(NOW())*1000` 才对;
- LLM 关键词阶段（每 chunk 两次远端往返）期间 **task/document 进度本来就不动**，
  60s 窗口 Δ进度和=0 不等于停摆 —— 判停摆要三条一起：任务进度和 5 分钟不动
  **且** `run refactor` 日志为 0 **且** GPU 功耗 ~25W 以下;
- LiteLLM/`run refactor` 日志在动 = 执行器活着，别急着 restart。restart 会换 consumer 名,
  把在飞任务变孤儿（铁律 1）。



## 六、验收工具

- **入库前体检（新增，跑批量前必过）**：`python scripts/ragflow_preflight.py`
  查 GPU 真伪 / 配置生效性 / 配置文件权限 / 补丁挂载 / 队列与孤儿；硬故障退 1。
- **一键流水线（新增）**：`bash scripts/ragflow_ingest_all.sh [源目录]`
  体检 → 行业库 → 公司库（绑输入指纹）→ 补漏 → 复位孤儿 → 推进解析 → 验收报告。
- **入库健康监控（唯一入口，含失败重触发 + 孤儿自愈）**：`python scripts/ragflow_ingest_monitor.py`
  （持续监控 `--loop 600`；只报告不重触发用 `--dry-run`；不修孤儿用 `--no-fix-orphans`）
- **取证留痕清理（新增）**：`python scripts/cleanup_audit_docs.py [--apply]`
  清 `_audit/runs/**` 误入库的采集取证文件。判据：纯流程记录（回执/清单/源文件副本/候选）
  + 与正常文档**篇名重复**的文章 → 删；篇名不重复的 → 保留（用户 2026-09-22 决策）。
  删除走 RAGFlow API（**不能 SQL 直删**，否则 ES 留孤儿 chunk），执行前自动备份清单。
- **陈旧容器日志清理（新增）**：`python scripts/ragflow_log_prune.py [--apply]`
  按容器短 ID 删旧实例日志（每次重建容器都会换 ID，旧日志永久堆积，实测曾达 1.1GB）。
  已并入每日维护第⑤步。宿主无权限时自动借容器内 root 删除。
- **GPU 解析启动/恢复（2026-09-30 新增，重建容器后唯一入口）**：
  `python scripts/ragflow_parse_recover.py [--apply]`
  五道就绪门：等 API 就绪 → 等执行器起满 → 陈旧消息判定+SETID → 重触发全部 `progress<1`
  （含孤儿/未入队/**失败**三类）→ 验收（GPU 进程数 / 显存 free≥红线 / arena 报错 /
  失败文档 / 空转 / **任务进度和**在涨）。硬故障退 1。详见铁律 7。
- 检索质量抽验：`python scripts/ragflow_retrieval_audit.py`（FAIL 才退 1）
  **2026-09-30 起分两套口径，别混用**：
  · `--golden`：**固定金标准集**（仅 `full` 层 ≥10 篇的库，固定种子洗牌后落盘
    `backups/governance/ragflow_retrieval_golden.json` 复用）→ **跨天可比**，做趋势监控；
  · `--vary-seed`：按当天日期轮换抽样 → 覆盖面巡检，**跨天不可比**，只报当日绝对值。
    （2026-09-30 我曾用轮换样本的 7/7/2 去比手册基线 10/5/1 而误判"质量退化"——
    两次样本根本不同，不可比。）
  **库规模分层**（判据 `tier_of`）：`sparse` ≤2 篇 / `thin` 3~9 篇 / `full` ≥10 篇。
  稀疏库零召回记 `NOHIT`→状态 `SPARSE`，**不计入 FAIL** —— 那是内容覆盖不足，不是链路故障。
  为什么必须分层：实测 1102 个库里 **625 个（57%）只有 1 篇**公司档案 md（深度研究标的仅 159 个），
  不分层则稀疏库天天 FAIL，把真故障淹进噪音，只能靠 `--max-fail-ratio` 一刀切容忍所有 FAIL。
  分层后输出两行：`链路健康: PASS/WARN/FAIL` 与 `内容覆盖: SPARSE/THIN`。
  **只有「检索异常」（probe 带 error）才无论哪层都判 FAIL** —— 那才是链路真坏。
- 产物可检索状态：`python scripts/backfill_reports_to_ragflow.py --product-status`
- 入库/解析总览：`python scripts/ragflow_ingest_report.py`
- 孤儿任务复位（容器重建后）：`python scripts/reset_stuck_parse.py --apply --stale-min 0`
- 孤儿任务**立即**复位（容器重建后 / 已确认停摆时）：`python scripts/reset_stuck_parse.py --apply --stale-min 0`

### 自愈工具的分工（2026-09-22 收敛为**一份实现**）

| 工具 | 角色 | 触发方式 |
|---|---|---|
| `ragflow_preflight.py` | 入库前**体检**（GPU 真伪/配置生效/权限/补丁） | 每次批量前（`ragflow_ingest_all.sh` 关卡 0.5） |
| **`ragflow_ingest_monitor.py`** | **唯一的监控 + 两级自愈入口** | `--loop 600`；**每日 21:30 `ragflow_sweep` 已调用** |
| `reset_stuck_parse.py` | **立即手工复位**孤儿（不等 2 轮判定，不重启容器） | 手工 / 流水线关卡 4 |

**两级自愈（都在 `ragflow_ingest_monitor.py` 内）**

判据：连续 ≥2 轮无进展 **且** 仍有解析中 **且** 近 `ACT_WINDOW`(300s) 秒日志**无 `set_progress`**
—— 第三条是关键，只靠 DB 计数会把 wedged worker 误判为"在跑"。

| 级别 | 动作 | 安全边界 |
|---|---|---|
| **① 轻量** | `requeue_failures`(progress=-1) + `requeue_orphans`(run=RUNNING 卡住) → API `/parse` 重触发，**不重启容器** | 同文档上限 2 次（`ragflow_requeued.jsonl`） |
| **② 深修** | 轻量试过仍停摆 → `deep_fix()`：restart 容器（清 worker 内存态）+ `UPDATE document SET run='0',progress=0`（解除 RUNNING 锁）+ 按 kb 分组 `POST /datasets/{kb}/chunks` 重投 | `DEEP_FIX_LIMIT=4` + `COOLDOWN=15min`（状态持久化在 `ragflow_deep_fix_state.json`） |

> **历史**：上述深修配方原在 `ragflow_parse_watchdog.py`（2026-09-11）里，但它**从 2026-09-11
> 22:36 起 11 天无人调度** —— 这直接导致 2026-09-22 的 775 篇孤儿卡死 100 分钟期间没有任何
> 自动动作（能力早就有，只是没在跑）。现已**并入监控**（监控被每日 sweep 调用），
> 并删除了独立看护脚本，消除"两份实现打架"的隐患。
> ⚠️ 但每日一次调用意味着**最坏自愈延迟约一天**；要缩短到分钟级需把监控注册成常驻任务
> （`--loop 600`）—— **定时任务创建需你明确指示，不擅自注册**。


### 监控自愈能力对照（2026-09-22 补齐）

| 故障类型 | 判据 | 自愈 |
|---|---|---|
| 文档**失败**（`progress=-1`） | MySQL 直查 | ✅ 原已支持（同一文档上限 2 次） |
| **孤儿任务**（`run='1'` 卡住） | 停摆连续 ≥2 轮无进展 且有解析中 | ✅ **本次新增**（此前只报警不修） |
| 投递停摆（队列 lag 大且速率归零） | Redis `XINFO GROUPS te.0.common`（**db 1**，非 db 0） | ⚠️ 只告警，按铁律 2 处理 |

> 注：Redis 口令取自 `ragflow/.env` 的 `REDIS_PASSWORD`，且**必须 `-n 1`** ——
> 在 db 0 查会看到 `DBSIZE=0`，误判"队列是空的"（2026-09-22 我据此误判过一轮）。


## 六·五、入库白名单（2026-09-22 立，**唯一判据**）

**用户口径**：入库的只有**企业研究资料** —— 公告 · 会议纪要 · 公司简报 · 券商报告 ·
自研的报告 · 年报 · 基础材料等；**资料搜集进度、研究日志等不属于企业研究资料的文档一律不入库**。

**判据真源**：`tradingagents/ingest_policy.py`（`classify(rel_path) -> (bool, reason)`）。

### 四层防护（2026-09-23 补齐，缺一层都可能复发）
| 层 | 位置 | 作用 |
|---|---|---|
| ① **收口硬闸** | `ragflow.ingest_document()` + `ingest_workflow_dir.upload_one()` | 上传前判白名单，不在内 → `status='rejected'`，**不发起上传**。任何路径都绕不过（含 ingest_local / 采集器 / agent 工具）；`ingest_local` 另以**相对目录完整路径**再过一次白名单（防 `_audit/取证留痕.md` 取裸名后漏网） |
| ② 源过滤 | `ingest_workflow_dir` · `ingest_industry_depth` · `backfill_reports_to_ragflow` 的 `iter_files` · `collect_industry_pack.copy_one`（行业归集/库间复制，复制端同样过闸，防污染借归集扩散） | 早过滤，避免把无用文件带进后续流程（也保证文件计数准确） |
| ③ **拒绝台账** | `backups/governance/ragflow_ingest_rejected.jsonl` | 每次拒绝都记账（时间/文件名/理由/来源）；`ragflow_ingest_report.py` 显示汇总。**静默拒绝与静默放行一样危险** |
| ④ 事后审计 | `scripts/ragflow_audit_non_research.py` | 保证「策略说的」=「库里存的」；也是唯一能发现"绕过收口点"的路径（如外部批量加载器） |

**回归测试**：`tests/test_ingest_policy.py`（59 例）—— 每个"应排除"用例对应一次真实踩坑，
"应入库"用例覆盖易被误伤的正当材料（历史命名目录 / 旧命名自研报告 / 行业会议纪要 /
未达门禁附属材料 / 裸公司档案·研报 pdf）。**改策略后必须跑它**，改严了会先红。
```bash
python -X utf8 -m pytest tests/test_ingest_policy.py -q
```

### `status='rejected'` 的语义（**不是 error**）
拒绝预期外的材料是**正常行为**，不是故障：
- 不重试、不让退出码变红；
- 各链统计里单列「拒绝(非研究资料)」一档，与「失败」分开；
- 汇总行的「拒绝」放在「失败」**之后** —— 保持既有解析正则
  `上传…去重跳过…失败…` 可匹配（下游 `ragflow_ingest` / `tools_cli` 靠它取数）。

### 为什么从黑名单改成白名单
黑名单是漏的：此前只排除 `_audit`/`__pycache__`/`meta.json`，实测知识库 **16666 篇里
混进 1733 篇非研究资料（10.4%）** —— 取证留痕 `_audit/` 1156、机器中间件 `.json` 412、
元数据 `meta.json` 111、修复备份 `.bak_*` 19、资料搜集进度 `采集缺口` 15、
OCR 中间产物 3、测试探针 6。它们与真实研究材料**抢检索命中位**，直接拉低信噪比
（最脏的 `企业库_300850` 一度 81% 是取证留痕）。

### 白名单要点
| 收 | 不收 |
|---|---|
| 目录段命中：`01_公告` `02_情绪分析` `03_研究报告` `04_会议纪要` `05_行业研究` `06_基础资料` `年报` + 各历史命名变体（`03研究报告PDF`/`04会议纪要`/`06_公众号文章`/`07_行业研究`…）+ 来源标记（`P0_本地资料`/`P1_公告原文`/`P4_券商研报`…）+ `会议纪要`/`附属材料_未达门禁`/`PDF` 等子目录 | `_audit/`（取证留痕）· `_隔离区_待人工/` · **所有 `.json`**（机器中间件：回执/清单/验收/元数据/哈希件）· `*.bak*`（修复备份）· `^采集缺口`（搜集进度）· `_*.md`（采集报告/分诊/待下载/存疑/优化方案）· `_ocr_output/` · `PROBE_*`（测试探针）· `07_数据底稿_*`（数据抽取件，待定夺） |
| 自研报告：`phaseN_*` 目录 / 旧命名 `<代码>_<公司>_<日期>_<时分秒>` / `_T1|T2|T5_` 文件名 | — |
| 裸文件：`<公司名>.md`（公司档案/简报）· 研报/纪要 `.pdf` | 裸 `.json` |

**默认拒绝**（不在白名单内一律不收）是刻意的：宁可漏入后人工补，也不要让日志/进度/
元数据悄悄污染检索。

### 审计与清理（保证「策略说的」=「库里存的」）
```bash
python scripts/ragflow_audit_non_research.py            # 审计：列出违规构成
python scripts/ragflow_audit_non_research.py --detail    # 列出每篇违规
python scripts/ragflow_audit_non_research.py --apply     # 清理（先备份清单，走 API 删除）
```
> 删除**必须走 RAGFlow API**（`DELETE /datasets/{kb}/documents`），不能 SQL 直删 —— 否则 ES 里留孤儿 chunk。
> 2026-09-22 实绩：1733 → **0 篇**，库内 14938 篇全部为研究资料。


## 七、行业库策略（2026-09-11 定案）

**不按细分产品门类建库** —— 用户口径：不可能为每个细分门类都搭行业库。据此：

- **"真行业名" = 申万一级行业名**（判据:`tradingagents.targets.sw_l1_industry_names()`
  = 申万 2021 版 31 名 ∪ 仓内 `sw_industry_l1.tsv` 旧版名的并集,共 37 个）。
  **细分产品门类不是行业名** —— `氮肥`(化肥品种)、`磷化工`(产业链环节)、`电池化学品`
  (产品门类)一律**不得**作为行业库键;用户口径:不可能为每个细分产品门类都搭建行业库。
  (该判据 2026-09-11 修正:此前只否定"主题/兜底",等于给细分门类开后门。)
- 主题/兜底类（具身智能、智驾、宠物食品、甜味剂、膳食纤维、"其他"）已移至
  `ragflow_kb_map.json` 的 `theme_kbs` 段,不参与行业检索、也不作行业口径。
- **写入端三处统一防线**:`create_target_kbs` / `setup_ragflow` / `ingest_workflow_dir`
  写 `industries` 前都调 `targets.industry_kb_name_reject_reason()`;判定与写回缩进
  (`KB_MAP_WRITE_INDENT=1`)只有一份实现。
- **缺失是常态，不是故障**：标的没有对口行业库时，行业库检索**优雅跳过**（不再抛错拖死
  企业库），行业证据由 *企业库 + 外部检索* 承担；体检（`preflight_delivery.py` / `targets.check`
  的 B2）只提示、不判失败。
- **分层回退**：没有细分行业库时，自动退到该标的的**申万一级**行业库（若已存在，见
  `ragflow._industry_l1_candidates`）；一级库也没有就跳过。
- **存量治理（只报告、不自动改）**：`data_governance_check.py` 的 C) 项报两类 ——
  ① **非一级名键**（当前 27 个细分门类,属历史建库 → 建议归并到对应一级库）；
  ② **孤岛键**（无标的引用、且不会被分层回退/一级镜像用到 → 可安全清理；
  注意"无引用"不等于无用,`机械设备` 就是镜像与回退的落点，故判据已排除这类一级库）。
- **注意反向操作**：`create_target_kbs.py --batch-missing` 会按**细分行业名**批量建库，与上述
  策略相悖；批量执行前请确认只针对真行业，否则会重新灌入主题/兜底键。
- 行业库空不代表出错：`data_governance_check.py` 已列出 0 文档的行业库（目前 机械设备/环保/
  石油石化 等为空）—— 回退到空库只会返回 0 条，检索会按相似度阈值自动回退企业库。

## 八、reranker 与文档元数据（2026-09-18 定案）

### reranker 接线（bge-reranker-v2-m3）

- 部署链早已存在但一直没接：TEI GPU 容器（`ragflow-tei-reranker-1`）+ 协议代理
  （`ragflow-tei-rerank-proxy-1`，127.0.0.1:6381，Jina 风格 → TEI /rerank），模型已注册为
  `LocalAI / bge-reranker-v2-m3 / rerank`。2026-09-18 起检索侧正式传 `rerank_id`。
- 开关（根 `.env`）：`RAGFLOW_RERANK=0` 关闭；`RAGFLOW_RERANK_ID` 覆盖模型引用
  （格式 `{model}@{factory}`，与 embedding 同风格）。
- **降级容错**：reranker 容器/代理挂掉时，`call_ragflow` 捕获错误码后去掉 rerank_id
  重试一次，并置进程级降级标记（本进程不再反复尝试）——检索链不会因 rerank 死。
  容器重启后新进程自动恢复 rerank。
- **⚠ 候选 >32 条会静默降级成纯向量检索（2026-09-30 修）**：TEI reranker 有
  `maximum allowed batch size 32`（启动参数未显式设置时的默认上限）。此前代理把
  `documents` **原样一次性转发**，超限即：
  ```
  TEI : ERROR rerank: batch size 48 > maximum allowed batch size 32  → 413 Payload Too Large
  代理: r.raise_for_status() 抛 HTTPError → Flask 500（**HTML 页面**，不是 JSON）
  RAGFlow: 命中上面的「降级容错」→ 去掉 rerank_id 重试 → **静默退化成纯向量检索**
  ```
  危险之处在于**三重静默**：TEI 只在自家日志报错、代理回 HTML 500、RAGFlow 按设计"优雅降级"，
  检索**照样返回结果**，只是相似度量纲从 rerank（阈值 0.30）悄悄变成向量（阈值 0.45），
  排序质量下降而无人察觉。
  **已修**：`ragflow/tei_rerank_proxy/app.py` 按 `MAX_BATCH=32` **分批**转发，
  片内 `index` 加 `start` 还原成全局下标，合并后**按分数重排**（TEI 单批返回即降序，
  跨批不重排顺序就乱了）；异常改回 **JSON 502** 而非 HTML 500；另加 `/health` 别名。
  实测 5/20/32/**33/50/64/100** 条候选全部 HTTP 200、条数正确、下标唯一且在范围内、
  跨批降序正确、目标文档全局下标定位准确；TEI 侧超限报错重启后归 0。
  ⚠ 改的是 **bind-mount 文件**，按铁律 9 **必须 `docker restart ragflow-tei-rerank-proxy-1`**
  （实测重启后 md5 与宿主一致才算生效）。
  注：现网 16045 次 rerank 调用、近 24h 降级 0 次，说明 top_k 还没顶到 32 —— 这是**潜在**故障，
  但一旦有人调大 `top_k` 或放宽 `similarity_threshold` 就会整片查询悄悄失去重排。
- **相似度量纲变了（两处口径，都别用向量时代的数字）**：rerank 分数整体下移、区分度变强，
  且与查询具体程度强相关（具体问相关命中 0.42~0.57；宽泛探针真相关也可能只有 0.2x）。
  ① **服务端截断**：RAGFlow 默认 `similarity_threshold=0.2` 会按 rerank 分误杀 ——
  接线当天实测检索质量审计 15/16 库零召回，修复后 `call_ragflow` 在 rerank 时显式传
  `similarity_threshold=0.05`（`RAGFLOW_RERANK_SERVER_THRESHOLD` 可覆盖），放行候选；
  ② **应用层回退门槛**：`_sim_threshold()` 双口径 —— rerank 0.30 / 向量 0.45
  （`RAGFLOW_SIM_THRESHOLD` 覆盖）。再校准用 `scripts/ragflow_retrieval_audit.py`
  收集分布，不要拍脑袋改。修复后审计：PASS 10 / WARN 5 / FAIL 1（FAIL 系单 md 稀疏库
  内容覆盖问题，向量口径同样零召回，与 rerank 无关）。
- 实测收益：延迟不升反降（0.66s → 0.2~0.4s，低分 chunk 被 threshold 截断）；
  rerank **治排序不治召回**——自产报告霸榜问题要靠下面的元数据过滤治本。

### 文档元数据（新鲜度/类型治理）

- 字段（全部字符串，从**文件名保守解析**，宁缺毋猜）：`doc_date`（资料日期，只认显式
  YYYYMMDD / YYYY-MM-DD / YYYY年MM月DD日）、`material_type`（自产/年报/半年报/季报/招股书/
  公告/纪要/研报/新闻/基础资料/行业资料/其他）、`fiscal_year`（财报年度，仅财报类）、
  `source_name`。**绝不能用入库时间冒充资料日期**——旧年报可能昨天才入库。
- 写入：新入库文档由 `ingest_document` / `_upload_to` 自动 PATCH（`RAGFLOW_DOC_META=0` 关，
  失败只记 warning 不阻塞入库）；存量用 `scripts/backfill_ragflow_metadata.py`
  （默认 dry-run，`--apply` 写入；幂等可重跑；留痕 `backups/governance/ragflow_meta_backfill.jsonl`）。
- 检索过滤：v0.27 `metadata_condition` 是**白名单语义**——没有元数据的文档一律不命中。
  ⚠ 存量回填未覆盖前**不得启用**，否则检索空转。覆盖率看回填留痕（2026-09-18 全量
  9559/9575 份已回填）。
- 排除自产研报（治"自引用循环"的召回层版本）：`ragflow.exclude_self_docs_condition()`
  生成 `material_type not is 自产` 条件，`query_company_docs(..., metadata_condition=...)`
  传入。应用层 `_render` 的同名过滤保留（双保险）。
- 新鲜度优先级 = **分层**而非全局时间排序：同源多版本靠 `ragflow_versions` 淘汰旧版；
  过期财报靠 `fiscal_year`/`doc_date` 条件过滤（如"财务数据只用最近 4 个财报期"）；
  权威老材料（招股书/年报原文）不因旧被压制——排序仍以相关性（rerank）为主。
