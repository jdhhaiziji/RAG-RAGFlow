# RAGFlow 知识库资产战略（2026-09-18 定稿）

> 定位:RAGFlow 知识库是**战略数据资产**,不是临时缓存。它同时服务
> **第一阶段**(report_full/T1–T5 研报流水线的采集证据链)与**第四阶段**
> (phase4 collector/QA 的事实核查与行业研究)。本文回答:资产由什么构成、
> 怎么保、怎么用、怎么演化。运维操作口径见 `OPS.md`,本文只谈策略。

## 一、资产盘点(2026-09-18 实测)

| 维度 | 现状 |
|---|---|
| 库规模 | 1014 个 dataset(983 企业库 + 行业库 + theme_kbs),文档 ~9,600 份 |
| 材料构成 | 年报/公告/招股书、券商研报、会议纪要、基础资料、行业材料、自产研报产物(T1/T2/T5/phase2 终版) |
| 数据落点 | 文档原件 MinIO `/mnt/data/ragflow/minio`;结构/元数据 MySQL volume `ragflow_mysql_data`;向量索引 ES volume `ragflow_esdata01`(合计 ~45GB) |
| 路由资产 | `ragflow_kb_map.json`(标的→企业库/行业库映射,含细分→申万一级两层) |
| 元数据 | doc_date / material_type / fiscal_year / source_name(2026-09-18 起入库即写,存量回填进行中) |

**资产的真实价值排序**:一手材料(年报/公告/纪要)> 券商研报 > 自产研报产物。
自产产物是"派生资产"——供人查阅与追溯,**不进 agent 证据链**(自引用循环教训,
2026-09-12 宝丰复盘),这条口径已由三层机制固化(召回层元数据过滤、渲染层过滤、
审计层同口径过滤)。

## 二、P0 —— 资产保全(当前最大短板:零备份)

现状:kb_map 有 json 备份、运维有 jsonl 留痕,但 **MinIO 原件、MySQL、ES 三个数据体
没有任何备份**。磁盘故障 = 全量资产灭失,重建成本 = 重新采集全部材料 + 数天全量解析
(上次 8720 篇全量解析耗时以天计)。

建议(按优先级):
1. **MySQL 每晚 dump**(MB 级,成本忽略):`docker exec ragflow-mysql-1 mysqldump ... rag_flow`
   → `backups/ragflow/mysql/YYYYMMDD.sql.gz`,保留 30 天。挂入 `ragflow_daily_maintenance`。
2. **MinIO 原件目录每日增量 rsync** 到**另一块物理盘**(至少)或异机:
   `rsync -a --delete /mnt/data/ragflow/minio/ <备份盘>/ragflow_minio/`。
   原件是不可再生的(外部研报 PDF 有下载时效,年报靠重新爬取),优先级高于一切。
3. ES 向量索引**不备份**(可由 MinIO+MySQL 重解析重建,属"可再生缓存");
   重建预案 = 全量重触发解析 + `ragflow_ingest_monitor --loop` 看护,写进 OPS 故障树即可。
4. `ragflow_kb_map.json` 已有备份机制,保持。

## 三、P1 —— 两阶段的差异化使用策略

### 第一阶段(report_full/T1–T5)
- **证据分级用 material_type 表达**:年报/公告(fiscal_year 定位财报期)> 券商研报 >
  纪要 > 新闻。采集 prompt 与 audit_missing 的"假缺失"判定应逐步改为引用元数据
  而非文件名字符串匹配(现在 `_SELF_DOC_PAT`/`RAGFLOW_PRECHECK_PAT` 都是名字正则,
  元数据覆盖 100% 后可切换为 `material_type` 查询,口径更稳)。
- **召回层排除自产**(回填完成后启用):`exclude_self_docs_condition()` 已就绪。
  实测(600938)"深水技术/高管简历"类查询 top5 曾被 phase1 产物占满,渲染层过滤
  救不回检索位。启用步骤:先影子对比(带/不带过滤各跑一次 audit 与真实查询,
  比较一手来源占比),确认后在 `query_company_docs` 默认启用。
- **时效性提问用 fiscal_year/doc_date 过滤**:"最近三年分红""2024 年产量"类问题,
  metadata_condition 限定财报期,防旧年报与新年报在证据链里打架。同样等回填
  覆盖达标后按需启用(白名单语义,覆盖不足的库会空转——启用前查回填留痕)。

### 第四阶段(phase4 collector/QA)
- `ragflow_search` 已同源接入 rerank(2026-09-18),排序口径与一阶段一致。
- phase4 的用法是**事实核查**(答案里的数字/事件回查企业库),对精度要求高于召回:
  建议核查类查询固定 `top_k=3` + 只信 `material_type ∈ {年报,公告,纪要}` 的命中
  (元数据覆盖后),券商研报命中降级为"参考",新闻命中不作核查依据。
- 跨公司隔离:工具返回层警示(第三层防线)+ phase2 组装期剔除 + 契约守卫,
  三处同口径(`dataflows/foreign_names.py`)。phase4 输出若要进交付件,
  同样过 `foreign_company_mentions`。

## 四、P2 —— 演化与生命周期

1. **库体检常态化**:`data_governance_check.py`(孤岛键/非一级名键/空库)与
   `ragflow_drift_audit.py`(库↔本地漂移)已有,建议与检索审计同频(每周)出报告;
   单 md 骨架库(new_target_readiness 建的占位库)在标的正式覆盖后应补材料,
   长期只有 1 份 md 的库要么补料要么并入行业库。
2. **材料缺口按查询失败驱动补**:检索"高管简历"类 0 命中是常态(库里就没有,
   不造数据)——审计留痕里的 0 召回查询清单就是采集侧的补料需求单
   (用户口径 2026-09-18:没有就是没有,不为凑覆盖率造材料)。
3. **容量规划**:45GB/千库,增长主要来自研报 PDF 与年报;MinIO 盘预留 2–3 倍空间,
   监控纳入 `port_health.py` 磁盘项。
4. **版本治理已闭环**(supersede_old_versions + prune 脚本),保持"同产物只留最新",
   历史版本如需追溯,靠本地磁盘产物(phase3_data/reports)而非 RAGFlow 多版本。
5. **元数据 schema 演进**:新增字段(如 `evidence_tier` 证据等级、`period_end` 财报
   截止日)一律走"入库写 + backfill 脚本补存量 + 幂等"三件套,禁止只改一头。

## 五、决策点(需拍板后才动)

| # | 事项 | 建议 |
|---|---|---|
| 1 | MySQL/MinIO 备份挂入每日维护 | 尽快(需提供备份盘路径) |
| 2 | 召回层"排除自产"默认启用 | 回填 100% + 影子对比通过后 |
| 3 | 一/四阶段证据分级切到 material_type 口径 | 回填 100% 后,随下一次 prompt 迭代 |
| 4 | 空库/骨架库清理或补料 | 每周体检报告驱动,逐个确认 |
