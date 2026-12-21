"""Beijing DashScope: bounded requests and validated, ordered dense embeddings."""

import logging
import os
import time
from functools import lru_cache

import httpx
import numpy as np

from por.config import Settings

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
EMBED = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"


class CloudError(RuntimeError):
    """Only operator-safe messages may be exposed to users."""


def post(client, url, payload, retries, *, submit=False):
    key = os.getenv("DASHSCOPE_API_KEY")
    if not key:
        raise CloudError("百炼凭据未配置")
    for attempt in range(retries + 1):
        delay = 2**attempt
        try:
            response = client.post(
                url, json=payload, headers={"Authorization": f"Bearer {key}"}
            )
            if response.status_code == 200:
                body = response.json()
                if not isinstance(body, dict) or body.get("code"):
                    raise CloudError("百炼服务返回异常")
                return body
            if response.status_code not in (429, 500, 502, 503, 504) or (
                submit and response.status_code != 429
            ):
                raise CloudError(
                    f"百炼请求失败 HTTP {response.status_code}，请检查权限及参数"
                )
            after = response.headers.get("Retry-After", "")
            if after.isdigit():
                delay = max(delay, min(20, int(after)))
        except httpx.TransportError as exc:
            # Submitting twice after an ambiguous timeout could create two paid jobs.
            if submit or not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise CloudError("百炼响应超时或中断，请核对任务后重试") from None
        except ValueError:
            raise CloudError("百炼响应格式错误") from None
        if attempt < retries:
            time.sleep(delay)
    raise CloudError("百炼暂不可用或限流，请稍后重试")


class BailianEmbedder:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = httpx.Client(timeout=settings.rag_timeout)
        self.total_tokens = 0

    def _encode(self, texts, kind):
        if not texts or any(not x.strip() or len(x.encode()) > 8000 for x in texts):
            raise CloudError("向量输入为空或过长，请重新分块")
        size = self.settings.rag_embedding_batch_size
        rows = []
        for i in range(0, len(texts), size):
            batch = texts[i : i + size]
            start = time.perf_counter()
            data = post(
                self.client,
                EMBED,
                {
                    "model": self.settings.rag_embedding_model,
                    "input": {"texts": batch},
                    "parameters": {
                        "text_type": kind,
                        "dimension": self.settings.rag_dimension,
                        "output_type": "dense",
                    },
                },
                self.settings.rag_retries,
            )
            try:
                used = int(data["usage"]["total_tokens"])
                self.total_tokens += used
                log.info(
                    "Bailian kind=%s items=%d tokens=%d elapsed_ms=%.0f",
                    kind,
                    len(batch),
                    used,
                    1000 * (time.perf_counter() - start),
                )
                items = sorted(
                    data["output"]["embeddings"], key=lambda x: x["text_index"]
                )
                if [x["text_index"] for x in items] != list(range(len(batch))):
                    raise ValueError
                v = np.asarray([x["embedding"] for x in items], dtype=np.float32)
                if v.shape != (len(batch), self.settings.rag_dimension):
                    raise ValueError
                norms = np.linalg.norm(v, axis=1, keepdims=True)
                if not np.isfinite(norms).all() or (norms <= 1e-12).any():
                    raise ValueError
                rows.append(v / norms)
            except (KeyError, TypeError, ValueError, OverflowError):
                raise CloudError("向量批次不完整或维度、序号、数值异常") from None
        return np.concatenate(rows)

    def encode_documents(self, texts):
        return self._encode(texts, "document")

    def encode_query(self, query):
        return self._encode([query], "query")[0]


@lru_cache(maxsize=2)
def cloud_embedder(settings: Settings):
    return BailianEmbedder(settings)
