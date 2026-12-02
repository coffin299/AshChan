"""OpenAI 互換 embeddings（NVIDIA NIM / LM Studio）。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

import openai
from openai import AsyncOpenAI

log = logging.getLogger(__name__)


class EmbedError(Exception):
    """埋め込み API の失敗。"""


def _is_content_safety(exc: BaseException) -> bool:
    """NIM のコンテンツセーフティ拒否（422 等）かどうか。"""
    # ステータスが取れれば 422 を優先判定
    status = getattr(exc, "status_code", None)
    # メッセージにも safety 文言が載る想定
    message = str(exc).lower()
    # 422 または本文に content safety があればセーフティ拒否とみなす
    return status == 422 or "content safety" in message


class Embedder:
    """passage / query モード対応の埋め込みクライアント。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        batch_size: int = 8,
        rpm: int = 40,
        timeout_sec: float = 120.0,
    ) -> None:
        self.model = model
        self.batch_size = max(1, batch_size)
        self.rpm = max(1, rpm)
        self._min_interval = 60.0 / self.rpm
        self._last_request = 0.0
        self._client = AsyncOpenAI(
            api_key=api_key or "missing",
            base_url=base_url,
            timeout=timeout_sec,
            max_retries=1,
        )
        self._cancel_check: Callable[[], bool] | None = None
        # インデックス中にスキップしたセーフティ拒否件数
        self.skipped_safety = 0

    def set_cancel_check(self, check: Callable[[], bool] | None) -> None:
        """キャンセル判定コールバックを設定する。"""
        self._cancel_check = check

    async def close(self) -> None:
        """HTTP クライアントを閉じる。"""
        await self._client.close()

    async def embed_passages(self, texts: list[str]) -> list[list[float] | None]:
        """文書用埋め込みを返す。セーフティ拒否は None。"""
        # passage は拒否チャンクを捨てて rebuild を継続する
        return await self._embed_many(texts, "passage", allow_skip_safety=True)

    async def embed_query(self, text: str) -> list[float]:
        """検索クエリ用埋め込みを返す。"""
        # query はスキップせず失敗を呼び出し側へ返す
        vectors = await self._embed_many([text], "query", allow_skip_safety=False)
        # スキップ無効なので先頭は必ずベクトル
        assert vectors[0] is not None
        return vectors[0]

    async def _embed_many(
        self,
        texts: list[str],
        input_type: str,
        *,
        allow_skip_safety: bool,
    ) -> list[list[float] | None]:
        """バッチ分割して埋め込みを取る。"""
        if not texts:
            return []
        if not self._client.api_key or self._client.api_key == "missing":
            raise EmbedError("embedding API key is missing")
        out: list[list[float] | None] = []
        for i in range(0, len(texts), self.batch_size):
            if self._cancel_check and self._cancel_check():
                raise EmbedError("cancelled")
            batch = texts[i : i + self.batch_size]
            vectors = await self._embed_batch(
                batch, input_type, allow_skip_safety=allow_skip_safety
            )
            out.extend(vectors)
        return out

    async def _throttle(self) -> None:
        """RPM 上限に合わせて待機する。"""
        elapsed = time.monotonic() - self._last_request
        wait = self._min_interval - elapsed
        if wait > 0:
            await asyncio.sleep(wait)

    async def _embed_batch(
        self,
        texts: list[str],
        input_type: str,
        *,
        allow_skip_safety: bool,
    ) -> list[list[float] | None]:
        """1 リクエスト分の埋め込み。セーフティ時は分割再試行。"""
        await self._throttle()
        model = self._model_for(input_type)
        try:
            # NIM は input_type、LM Studio 等は suffix モデル名で通す
            try:
                response = await self._client.embeddings.create(
                    model=self.model,
                    input=texts,
                    extra_body={"input_type": input_type},
                )
            except (openai.BadRequestError, TypeError):
                response = await self._client.embeddings.create(
                    model=model,
                    input=texts,
                )
        except (openai.APIError, openai.APIConnectionError) as exc:
            # セーフティ拒否なら分割 or 単発スキップで継続を試みる
            if allow_skip_safety and _is_content_safety(exc):
                return await self._embed_batch_safety_fallback(
                    texts, input_type, exc
                )
            log.warning("embedding request failed: %s", exc)
            raise EmbedError(str(exc)) from exc
        finally:
            self._last_request = time.monotonic()
        ordered = sorted(response.data, key=lambda d: d.index)
        return [list(item.embedding) for item in ordered]

    async def _embed_batch_safety_fallback(
        self,
        texts: list[str],
        input_type: str,
        exc: BaseException,
    ) -> list[list[float] | None]:
        """content safety 時: バッチ分割、単発は None でスキップ。"""
        # 複数件なら半分に割ってどちらが拒否か切り分ける
        if len(texts) > 1:
            mid = len(texts) // 2
            log.warning(
                "embedding content safety on batch size=%s; splitting",
                len(texts),
            )
            left = await self._embed_batch(
                texts[:mid], input_type, allow_skip_safety=True
            )
            right = await self._embed_batch(
                texts[mid:], input_type, allow_skip_safety=True
            )
            return left + right
        # 単発拒否はインデックスから除外して rebuild を止めない
        preview = texts[0][:80].replace("\n", " ")
        log.warning(
            "embedding skipped by content safety: %s… (%s)",
            preview,
            exc,
        )
        self.skipped_safety += 1
        return [None]

    def _model_for(self, input_type: str) -> str:
        """OpenAI 互換向けに -passage / -query を付ける。"""
        base = self.model
        if base.endswith(("-passage", "-query")):
            return base
        # NIM EmbedQA / Nemotron Embed 系は -passage / -query サフィックスが必要
        lowered = base.lower()
        # nv-embedqa / embedqa / nemotron*embed（3 / 3.5 等）をまとめて判定
        needs_suffix = (
            "nv-embedqa" in lowered
            or "embedqa" in lowered
            or ("nemotron" in lowered and "embed" in lowered)
        )
        # 該当モデルなら LM Studio 向けにモード付き名前へ変換
        if needs_suffix:
            return f"{base}-{input_type}"
        return base
