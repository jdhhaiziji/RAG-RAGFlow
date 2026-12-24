# -*- coding: utf-8 -*-
"""限制视觉栈线程数(由 docker-compose 挂载到 site-packages)。

背景:RAGFlow 任务执行器的 cv2/torch 各自按宿主机核数开线程池,多个执行器互相踩踏
(实测负载 150+/32 核)。此钩子在解释器启动时统一压线程数 —— 推理已在 GPU,
CPU 只做预处理。

## 2026-09-22 修正:改为**从环境变量读**,不再硬编码
此前这里硬写 4,而 compose 里的 `TORCH_NUM_THREADS / OMP_NUM_THREADS /
OPENBLAS_NUM_THREADS / MKL_NUM_THREADS / NUMEXPR_NUM_THREADS` 都是 **3**
(6 执行器 × 3 = 18 线程,对齐 16 核配额)。sitecustomize 在解释器启动时把 torch
**又覆盖回 4** → 实际 6 × 4 = **24 线程挤在 16 核**上,属过订,与设计意图相反。
而且本文件的 docstring 当时还写着"已由 *_NUM_THREADS=4 治理",注释也过期了。

现在:线程数**只认环境变量**(与 compose 单一真源),读不到才回落到 3。
以后调并发只需改 compose 一处,不会再出现两处打架。
"""
import os


def _threads() -> int:
    for var in ("TORCH_NUM_THREADS", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        raw = os.environ.get(var)
        if raw:
            try:
                n = int(raw)
                if n > 0:
                    return n
            except ValueError:
                pass
    return 3          # 6 执行器 × 3 = 18 线程,对齐 16 核配额(compose 注释里的原设计)


_N = _threads()

try:
    import cv2

    cv2.setNumThreads(_N)
except Exception:  # noqa: BLE001
    pass

try:
    import torch

    torch.set_num_threads(_N)
except Exception:  # noqa: BLE001
    pass
