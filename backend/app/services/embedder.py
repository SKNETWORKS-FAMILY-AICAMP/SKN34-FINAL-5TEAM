"""문장을 숫자 벡터로 바꾸는 임베딩 모델 래퍼 (fastembed, ONNX 기반이라 PyTorch가 필요 없다).

모델은 처음 쓸 때 한 번만 내려받아 메모리에 올린다 (질문마다 다시 읽으면 수 초씩 걸린다).
설치되어 있지 않거나 모델을 못 받으면 EmbedderUnavailable을 던지고, 호출한 쪽은 단어 기반 검색으로 대체한다.
"""

import logging
import threading

import numpy as np

from app.core.config import settings

logger = logging.getLogger("app.embedder")

# e5 계열은 질문과 문서에 서로 다른 접두어를 붙여야 성능이 나온다. 다른 모델은 접두어가 없다
_PREFIXES = {"e5": ("query: ", "passage: ")}


class EmbedderUnavailable(RuntimeError):
    """임베딩 모델을 쓸 수 없다 (패키지 미설치, 모델 다운로드 실패 등)."""


def _prefixes(model_name: str) -> tuple[str, str]:
    lowered = model_name.lower()
    return next((p for key, p in _PREFIXES.items() if key in lowered), ("", ""))


class Embedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self._query_prefix, self._passage_prefix = _prefixes(model_name)
        self._model = None
        self._lock = threading.Lock()  # 요청이 동시에 와도 모델은 한 번만 올린다

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    try:
                        from fastembed import TextEmbedding
                    except ImportError as exc:
                        raise EmbedderUnavailable("fastembed가 설치되어 있지 않습니다.") from exc
                    try:
                        logger.info("임베딩 모델 로드: %s", self.model_name)
                        self._model = TextEmbedding(model_name=self.model_name)
                    except Exception as exc:  # noqa: BLE001 — 다운로드·형식 오류 등 원인이 다양하다
                        raise EmbedderUnavailable(f"모델을 불러오지 못했습니다: {exc.__class__.__name__}") from exc
        return self._model

    def _encode(self, texts: list[str], prefix: str) -> np.ndarray:
        vectors = np.array(list(self._load().embed([prefix + t for t in texts], batch_size=16)), dtype=np.float32)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)  # 길이를 1로 맞추면 내적 = 코사인 유사도

    def encode_passages(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts, self._passage_prefix)

    def encode_query(self, text: str) -> np.ndarray:
        return self._encode([text], self._query_prefix)[0]


_embedder: Embedder | None = None


def get_embedder() -> Embedder:
    """설정(RAG_EMBEDDING_MODEL)의 모델을 쓰는 공용 임베더. 모델이 지정되지 않았으면 쓸 수 없다."""
    global _embedder
    if not settings.rag_embedding_model:
        raise EmbedderUnavailable("RAG_EMBEDDING_MODEL이 비어 있습니다.")
    if _embedder is None or _embedder.model_name != settings.rag_embedding_model:
        _embedder = Embedder(settings.rag_embedding_model)
    return _embedder


def warm_up() -> None:
    """모델을 미리 올려 둔다. 서버를 켠 직후 백그라운드에서 부르면 첫 질문이 모델 로딩을 기다리지 않는다."""
    try:
        get_embedder().encode_query("준비")
    except EmbedderUnavailable as exc:
        logger.warning("임베딩 모델 준비 실패 (공고 필드 검색으로 대체됩니다): %s", exc)
    except Exception:  # noqa: BLE001 — 준비 실패가 서버 시작을 막으면 안 된다
        logger.exception("임베딩 모델 준비 중 예상치 못한 오류")
