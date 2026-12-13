"""向量化客户端：OpenAI 兼容的 /embeddings 接口。

只发送合同元数据与用户问题。失败直接抛出，不重试、不换模型：索引构建失败要整体回滚，
查询时向量化失败属于降级，由调用方按 M2 的预算规则标记，而不是在这里悄悄绕过。
"""

import httpx

from askdata.app.settings import Settings

# 百炼 text-embedding-v4 单次请求最多 10 条
_BATCH = 10


class EmbeddingError(RuntimeError):
    pass


class EmbeddingClient:
    def __init__(self, settings: Settings, timeout_s: float = 30.0) -> None:
        self._url = settings.embedding_base_url.rstrip("/") + "/embeddings"
        self._key = settings.embedding_api_key.get_secret_value()
        self.model = settings.embedding_model
        self.dimensions = settings.embedding_dimensions
        self._timeout = timeout_s

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for i in range(0, len(texts), _BATCH):
                vectors.extend(await self._embed_batch(client, texts[i : i + _BATCH]))
        return vectors

    async def _embed_batch(self, client: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        resp = await client.post(
            self._url,
            headers={"Authorization": f"Bearer {self._key}"},
            json={
                "model": self.model,
                "input": batch,
                "dimensions": self.dimensions,
                "encoding_format": "float",
            },
        )
        if resp.status_code != 200:
            # 响应体里是服务方的错误说明，不含请求头里的密钥
            raise EmbeddingError(f"向量化请求失败 {resp.status_code}：{resp.text[:300]}")
        data = sorted(resp.json()["data"], key=lambda d: d["index"])
        vectors = [d["embedding"] for d in data]
        if len(vectors) != len(batch):
            raise EmbeddingError(f"请求 {len(batch)} 条，返回 {len(vectors)} 条")
        for v in vectors:
            if len(v) != self.dimensions:
                raise EmbeddingError(f"返回向量维度 {len(v)}，配置为 {self.dimensions}")
        return vectors
