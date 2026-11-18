"""공고문 조각을 저장하고 비슷한 조각을 찾는 벡터 DB (Chroma, 파일로 저장되는 내장형).

조각마다 (글, 임베딩 벡터, 어느 공고의 몇 번째 조각인지)를 저장한다. 검색할 때는 "이 공고의 조각만"
조건(metadata filter)을 걸어 질문과 가장 가까운 조각을 찾는다. 열어 둔 공고 밖의 글은 읽지 않는다 (REQ-07).

나중에 pgvector 등으로 바꾸더라도 이 파일의 클래스만 고치면 되도록, 호출하는 쪽(listing_rag.py)은
chromadb를 직접 쓰지 않는다.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.core.config import settings

logger = logging.getLogger("app.vector_store")

COLLECTION = "notice_chunks"
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "data" / "vectordb"


@dataclass
class VectorHit:
    index: int  # 공고 안에서 몇 번째 조각인가
    text: str
    score: float  # 코사인 유사도 (1에 가까울수록 비슷)


def _where(source: str, external_id: str) -> dict:
    return {"$and": [{"source": source}, {"external_id": external_id}]}


class NoticeVectorStore:
    def __init__(self, path: Path):
        import chromadb  # 설치되어 있지 않으면 여기서 ImportError → 호출한 쪽이 대체 검색으로 간다

        self._client = chromadb.PersistentClient(path=str(path))
        # 코사인 거리 기준. 임베딩을 길이 1로 맞춰 저장하므로 유사도 = 1 - 거리
        self._col = self._client.get_or_create_collection(COLLECTION, configuration={"hnsw": {"space": "cosine"}})

    def count(self) -> int:
        return self._col.count()

    def notice_hash(self, source: str, external_id: str) -> str | None:
        """이 공고가 저장돼 있으면 저장 당시 원문의 해시, 없으면 None. 원문이 바뀌었는지 비교하는 데 쓴다."""
        found = self._col.get(where=_where(source, external_id), limit=1, include=["metadatas"])
        return found["metadatas"][0].get("doc_hash") if found["ids"] else None

    def has_notice(self, source: str, external_id: str) -> bool:
        return self.notice_hash(source, external_id) is not None

    def replace_notice(self, source: str, external_id: str, doc_hash: str, chunks: list[str], vectors: np.ndarray) -> None:
        """공고의 조각을 통째로 바꿔 넣는다. 먼저 지우고 넣으므로 여러 번 불러도 중복이 쌓이지 않는다."""
        self._col.delete(where=_where(source, external_id))
        if not chunks:
            return
        self._col.add(
            ids=[f"{source}:{external_id}:{i}" for i in range(len(chunks))],
            embeddings=vectors.astype(np.float32).tolist(),
            documents=chunks,
            metadatas=[
                {"source": source, "external_id": external_id, "chunk_index": i, "doc_hash": doc_hash}
                for i in range(len(chunks))
            ],
        )

    def query(self, source: str, external_id: str, vector: np.ndarray, k: int) -> list[VectorHit]:
        """이 공고의 조각 중 질문과 가장 가까운 k개를 가까운 순으로 돌려준다."""
        result = self._col.query(
            query_embeddings=[vector.astype(np.float32).tolist()],
            n_results=k,
            where=_where(source, external_id),
            include=["documents", "metadatas", "distances"],
        )
        return [
            VectorHit(index=int(meta["chunk_index"]), text=doc, score=1.0 - float(dist))
            for doc, meta, dist in zip(result["documents"][0], result["metadatas"][0], result["distances"][0])
        ]

    def notice_vectors(self, source: str, external_id: str) -> tuple[list[str], np.ndarray] | None:
        """이 공고의 조각과 임베딩을 원래 순서대로 한 번에 꺼낸다. 저장돼 있지 않으면 None.

        검색은 공고 1건(평균 약 100조각) 안에서만 하므로, HNSW 색인으로 근사 검색(query)을 하는 것보다
        조각 벡터를 꺼내 질문 벡터와 직접 내적하는 편이 빠르고 결과도 정확(전수 비교)하다.
        PC에서 측정한 query(k=조각 수) 방식은 질문 하나에 p50 1.8초였다 (eval/rag_bench_result.json).
        """
        found = self._col.get(where=_where(source, external_id), include=["documents", "metadatas", "embeddings"])
        if not found["ids"]:
            return None
        order = sorted(range(len(found["ids"])), key=lambda n: found["metadatas"][n]["chunk_index"])
        vectors = np.asarray(found["embeddings"], dtype=np.float32)[order]
        return [found["documents"][n] for n in order], vectors

    def delete_notice(self, source: str, external_id: str) -> None:
        """공고의 조각을 모두 지운다 (마감·취소된 공고 정리)."""
        self._col.delete(where=_where(source, external_id))

    def stored_notices(self) -> set[tuple[str, str]]:
        """저장돼 있는 (출처, 공고번호) 목록. 조각마다 메타데이터를 읽으므로 정리 작업에서만 쓴다."""
        found = self._col.get(include=["metadatas"])
        return {(m["source"], m["external_id"]) for m in found["metadatas"]}

    def notice_chunks(self, source: str, external_id: str) -> list[str]:
        """저장된 이 공고의 조각을 원래 순서대로 돌려준다 (단어 기반 검색과 합칠 때 쓴다)."""
        found = self._col.get(where=_where(source, external_id), include=["documents", "metadatas"])
        order = sorted(range(len(found["ids"])), key=lambda n: found["metadatas"][n]["chunk_index"])
        return [found["documents"][n] for n in order]


_store: NoticeVectorStore | None = None
_store_failed = False


def get_store() -> NoticeVectorStore | None:
    """벡터 DB가 있으면 열고, 없거나 열 수 없으면 None (→ 단어 기반 검색으로 대체).

    인덱스를 아직 만들지 않았으면(폴더 없음) 열지 않는다. 검색만 하다가 빈 DB가 만들어지는 걸 막는다.
    """
    global _store, _store_failed
    if _store is not None or _store_failed:
        return _store
    path = Path(settings.vector_db_path) if settings.vector_db_path else DEFAULT_PATH
    if not path.exists():
        return None
    try:
        _store = NoticeVectorStore(path)
    except Exception as exc:  # noqa: BLE001 — 패키지 미설치, 파일 손상 등
        _store_failed = True
        logger.warning("벡터 DB를 열지 못해 단어 기반 검색을 씁니다: %s", exc.__class__.__name__)
    return _store
