"""本地 Ollama BGE-M3 向量客户端。"""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from typing import Any

import aiohttp

from .settings import Settings

EMBED_PATH = "/api/embed"


class EmbeddingError(RuntimeError):
    def __init__(self, message: str, *, code: str = "embedding_error") -> None:
        super().__init__(message)
        self.code = code


class OllamaEmbedder:
    """只依赖 Ollama /api/embed，不下载模型、不引入额外服务。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._cache_limit = 256
        self._last_health: tuple[float, dict[str, Any]] | None = None

    @property
    def base_url(self) -> str:
        return str(self.settings.get("embedding_url") or "").rstrip("/")

    @property
    def model(self) -> str:
        return str(self.settings.get("embedding_model") or "bge-m3")

    @property
    def expected_dim(self) -> int:
        return int(self.settings.get("embedding_dim") or 1024)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(
                total=float(self.settings.get("embedding_timeout") or 8)
            )
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def health(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force
            and self._last_health is not None
            and now - self._last_health[0] < 10
        ):
            return dict(self._last_health[1])

        started = time.perf_counter()
        result: dict[str, Any] = {
            "ok": False,
            "url": self.base_url,
            "model": self.model,
            "expected_dim": self.expected_dim,
        }
        try:
            vectors = await self.embed(["苏知晚"], use_cache=False)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            dim = len(vectors[0]) if vectors else 0
            result.update(
                {
                    "ok": dim == self.expected_dim,
                    "dim": dim,
                    "latency_ms": elapsed,
                    "message": (
                        f"连接正常，维度 {dim}"
                        if dim == self.expected_dim
                        else f"维度不匹配：期望 {self.expected_dim}，实际 {dim}"
                    ),
                }
            )
        except EmbeddingError as exc:
            result.update(
                {
                    "ok": False,
                    "code": exc.code,
                    "message": str(exc),
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
        except Exception as exc:  # noqa: BLE001
            result.update(
                {
                    "ok": False,
                    "code": "unexpected",
                    "message": f"{type(exc).__name__}: {exc}",
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
        self._last_health = (now, dict(result))
        return result

    async def embed(
        self,
        texts: list[str] | tuple[str, ...],
        *,
        use_cache: bool = True,
    ) -> list[list[float]]:
        items = [str(t or "").strip() for t in texts]
        if not items:
            return []
        if any(not item for item in items):
            raise EmbeddingError("不能对空文本生成向量", code="empty_input")

        results: list[list[float] | None] = [None] * len(items)
        pending: list[tuple[int, str]] = []
        if use_cache:
            for idx, item in enumerate(items):
                cached = self._cache.get(item)
                if cached is not None:
                    self._cache.move_to_end(item)
                    results[idx] = cached
                else:
                    pending.append((idx, item))
        else:
            pending = list(enumerate(items))

        if pending:
            vectors = await self._request([item for _, item in pending])
            if len(vectors) != len(pending):
                raise EmbeddingError(
                    f"Ollama 返回向量数量异常：期望 {len(pending)}，实际 {len(vectors)}",
                    code="bad_response",
                )
            for (idx, item), vector in zip(pending, vectors):
                self._check_vector(vector)
                results[idx] = vector
                if use_cache:
                    self._cache[item] = vector
                    self._cache.move_to_end(item)
                    while len(self._cache) > self._cache_limit:
                        self._cache.popitem(last=False)

        return [vector for vector in results if vector is not None]

    async def _request(self, texts: list[str]) -> list[list[float]]:
        url = f"{self.base_url}{EMBED_PATH}"
        payload = {"model": self.model, "input": texts}
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                session = await self._get_session()
                async with session.post(url, json=payload) as resp:
                    raw = await resp.text()
                    if resp.status != 200:
                        raise EmbeddingError(
                            f"Ollama HTTP {resp.status}: {raw[:200]}",
                            code="http_error",
                        )
                    data = await resp.json(content_type=None)
                vectors = data.get("embeddings") if isinstance(data, dict) else None
                if not isinstance(vectors, list):
                    raise EmbeddingError(
                        "Ollama 响应缺少 embeddings 字段", code="bad_response"
                    )
                return [[float(x) for x in vector] for vector in vectors]
            except asyncio.TimeoutError as exc:
                last_error = EmbeddingError(
                    f"Ollama 请求超时（{self.settings.get('embedding_timeout')}s）",
                    code="timeout",
                )
            except aiohttp.ClientError as exc:
                last_error = EmbeddingError(
                    f"无法连接 Ollama（{self.base_url}）：{exc}",
                    code="connection_error",
                )
            except EmbeddingError as exc:
                last_error = exc
                if exc.code in ("bad_response",):
                    break
            except Exception as exc:  # noqa: BLE001
                last_error = EmbeddingError(
                    f"Ollama 调用失败：{type(exc).__name__}: {exc}",
                    code="unexpected",
                )
            if attempt == 0:
                await asyncio.sleep(0.4)
        assert last_error is not None
        raise last_error

    def _check_vector(self, vector: list[float]) -> None:
        dim = len(vector)
        if dim != self.expected_dim:
            raise EmbeddingError(
                f"BGE-M3 维度不匹配：期望 {self.expected_dim}，实际 {dim}。"
                "请确认 Ollama 中 bge-m3 模型未被替换。",
                code="dim_mismatch",
            )


def l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vector))
    if norm <= 1e-12:
        return [0.0 for _ in vector]
    return [float(x) / norm for x in vector]


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))
