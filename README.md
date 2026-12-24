# RAGFlow 生产部署（ragflow-gpu v0.27.2 · 本机定制）

本仓库托管本机 RAGFlow（`ragflow-ragflow-cpu-1` 全栈）的**定制层**：补丁、compose 覆盖、
运维手册。上游源码不在仓库内，以 `infiniflow/ragflow` v0.27.x 为基线。

## 内容

```
deployment/
├── docker-compose.yml / docker-compose-base.yml / docker-compose.override.yml
├── patches/            # 运行时补丁（bind mount 进容器）
│   ├── pdf_parser.py   # 扫描页 OCR: OCR Hub qwen3.5-ocr → RapidOCR → DeepDoc 三级回退;
│   │                   # 长图 2240px 分块防 OpenCV SHRT_MAX 崩溃; 表格双通道质量门
│   ├── naive.py        # chunk 流程修复
│   ├── misc_utils.py   # 去掉热路径 pip install torch
│   ├── ocr_rec_safe.py # CUDA BFCArena 不足时逐行 CPU 回退
│   └── file_service.py # 去重分支事务修复
├── patchfiles/         # 同一组补丁的 unified diff 形式
├── entrypoint.sh       # --workers=2（大吞吐批处理预案）
├── OPS.md              # 运维手册：铁律、arena 判据、重启纪律
└── mysql_conf/ sitecustomize.py init.sql ...
```

## 关键配置

- 2 个 task_executor（2026-11-30 预案：日常 1，大吞吐批处理恢复 2）
- `OCR_GPU_MEM_LIMIT_MB=8192`、`DEVICE=gpu`
- 扫描页 OCR 走 OCR Hub qwen3.5-ocr（scene=text），本地 GPU 只承担布局/嵌入/回退
- OCR 表格质量门：qwen text/table 双通道 + 数字覆盖率 ≥0.85 + 结构校验，不通过隔离不入证

## 纪律（摘自 OPS.md）

- 改 bind mount 文件后必须重建容器才生效；重启前确认无活跃解析任务
- 容器重启会丢 Redis 在途任务 → 文档停留 RUNNING+部分进度；
  每日 sweep（UNSTART + stale RUNNING>120min）自动回收，单次 ≤500 份
- 判据：`bfc_arena` 错误必须为 0；`document.progress<0` 必须为 0
- `.env` 含全部凭据，**不入库**；compose 一律 `${VAR}` 引用
