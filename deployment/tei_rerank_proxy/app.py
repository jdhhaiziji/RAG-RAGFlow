# -*- coding: utf-8 -*-
"""Jina/OpenAI 风格 rerank 协议 → HuggingFace TEI /rerank 的薄适配器。

RAGFlow 的 LocalAIRerank 客户端 POST {model, query, documents, top_n} 并期待
{results:[{index, relevance_score}]}；TEI 的 /rerank 接受 {query, texts, ...}
返回 {results:[{index, score}]}。本服务做字段翻译 + **分批**,无其他逻辑。

## 2026-09-30 修:候选 >32 条时静默降级为纯向量检索
TEI reranker 有 `maximum allowed batch size 32`(启动参数未显式设置时的默认上限)。
此前本代理把 `documents` 原样一次性转发,超过 32 条就:
    TEI: `ERROR rerank: batch size 48 > maximum allowed batch size 32` → **413 Payload Too Large**
    代理: `r.raise_for_status()` 抛 HTTPError → Flask **500**(HTML 页面,非 JSON)
    RAGFlow: 捕获错误码后**去掉 rerank_id 重试一次**(见 ragflow/OPS.md 八「降级容错」)
             → **静默退化成纯向量检索**,相似度量纲也随之改变(阈值口径 rerank 0.30 / 向量 0.45)
实测证据:代理已成功服务 16045 次 rerank、近 24h 降级 0 次,说明**现网 top_k 还没顶到 32**;
但这是**潜在**故障,且失败是静默的 —— 一旦有人调大 top_k / 放宽 similarity_threshold
就会整片查询悄悄失去重排。故在代理层分批根治(TEI 侧无需改启动参数)。

分批语义:按 MAX_BATCH 切片,各片的 `index` 是**片内下标**,回填时加 `start` 还原成
全局下标;合并后按分数降序(TEI 单批返回即降序,跨批必须重排,否则顺序错乱)。
"""
import os

from flask import Flask, jsonify, request
import requests

TEI_URL = os.environ.get("TEI_RERANK_URL", "http://tei-reranker:80")  # compose 网络内的 TEI 服务
# TEI 的 maximum allowed batch size。留 1 条余量以防 TEI 计数口径与文档数不完全一致
# (实测送 50 条时 TEI 报的是 "batch size 48")。可用环境变量覆盖。
MAX_BATCH = max(1, int(os.environ.get("TEI_MAX_BATCH", "32")))
TIMEOUT = float(os.environ.get("TEI_TIMEOUT", "60"))

app = Flask(__name__)


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/health")          # 常见探活别名(2026-09-30 加:运维脚本两种写法都在用)
def health_alias():
    return jsonify({"status": "ok", "tei_url": TEI_URL, "max_batch": MAX_BATCH})


@app.post("/rerank")
def rerank():
    data = request.get_json(force=True) or {}
    query = data.get("query", "") or ""
    docs = data.get("documents") or []
    model = data.get("model", "")
    if not docs:
        return jsonify({"model": model, "results": []})

    scores: list[float | None] = [None] * len(docs)
    n_batches = 0
    try:
        for start in range(0, len(docs), MAX_BATCH):
            chunk = docs[start:start + MAX_BATCH]
            r = requests.post(
                f"{TEI_URL}/rerank",
                json={"query": query, "texts": chunk, "raw_scores": False},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            res = r.json()
            items = res.get("results", []) if isinstance(res, dict) else res
            for d in items:
                gi = start + int(d["index"])          # 片内下标 → 全局下标
                if 0 <= gi < len(scores):
                    scores[gi] = float(d["score"])
            n_batches += 1
    except Exception as exc:  # noqa: BLE001 — 必须回 JSON,否则 RAGFlow 只看到 HTML 500
        app.logger.warning("rerank 失败(model=%s, docs=%d, batches=%d): %s: %s",
                           model, len(docs), n_batches, type(exc).__name__, exc)
        # 回 502 + JSON:让上游拿到可解析的错误体,而不是 Flask 的 HTML 错误页
        return jsonify({"model": model, "error": f"{type(exc).__name__}: {exc}",
                        "documents": len(docs), "batches_done": n_batches}), 502

    results = [{"index": i, "relevance_score": s}
               for i, s in enumerate(scores) if s is not None]
    results.sort(key=lambda x: -x["relevance_score"])   # 跨批合并后必须重排
    if n_batches > 1:
        app.logger.info("rerank 分批:docs=%d batches=%d max_batch=%d",
                        len(docs), n_batches, MAX_BATCH)
    return jsonify({"model": model, "results": results})
