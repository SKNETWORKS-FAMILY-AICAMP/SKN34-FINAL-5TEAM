"""LLM 호출. OpenAI와 같은 형식의 채팅 API(OpenAI, Ollama 등)를 부른다.

실패하면 이유를 로그로 남기고, 일시적인 오류(시간 초과·429·5xx)만 한 번 더 시도한다.
질문 내용과 API 키는 로그에 남기지 않는다 (예외 메시지에 요청 정보가 들어 있을 수 있어 종류만 남긴다).
"""

import logging
import re
import time

import httpx

from app.core.config import settings

logger = logging.getLogger("app.chat")

OPENAI_HOST = "api.openai.com"
LLM_ATTEMPTS = 2  # 처음 1번 + 일시적 오류일 때 1번 더
LLM_RETRY_WAIT_SECONDS = 1.0
MAX_TOKENS = 400

NOT_FOUND = "이 공고에서 확인되지 않았습니다."

EVIDENCE_SYSTEM = (
    "한국 청약 공고 안내 도우미다. 아래 번호가 붙은 근거(공고 문장, [제도 기준]·[이 공고 …] 같은 지식 그래프 사실)만 보고 "
    "한국어로 쉽게 설명하라. [제도 기준]은 일반 기준이므로 '공고문에서 최종 확인'하라고 덧붙여라. "
    "답의 문장마다 근거로 쓴 문장 번호를 [1]처럼 적어라. "
    f"공고 문장에 답이 없으면 추측하지 말고 '{NOT_FOUND}'라고만 답하라. "
    "자격 여부, 가점, 대출 한도는 계산하지 말고 추천 API와 대출 API를 쓰라고 하라."
)
TERM_SYSTEM = (
    "한국 청약 용어만 한국어로 쉽게 설명하라. 자격과 금액은 계산하지 말고 "
    "/recommendations 와 /loans/match 를 안내하라. 모르면 공고를 보라고 하라."
)


def _is_openai() -> bool:
    return OPENAI_HOST in settings.llm_base_url


def llm_available() -> bool:
    """OpenAI는 키가 있어야 쓰고, 로컬 서버(Ollama 등)는 키 없이 쓴다."""
    if not settings.llm_base_url or not settings.llm_model:
        return False
    return bool(settings.openai_api_key) if _is_openai() else True


def build_messages(question: str, evidence: list[str]) -> list[dict]:
    """공고 문장(evidence)이 있으면 번호를 붙여 그 문장만 보고 답하게 하고, 없으면 용어만 설명하게 한다."""
    if evidence:
        numbered = "\n".join(f"[{i}] {row}" for i, row in enumerate(evidence, 1))
        return [
            {"role": "system", "content": EVIDENCE_SYSTEM},
            {"role": "user", "content": f"근거:\n{numbered}\n질문: {question}"},
        ]
    return [{"role": "system", "content": TERM_SYSTEM}, {"role": "user", "content": question}]


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    if settings.openai_api_key and _is_openai():
        headers["Authorization"] = f"Bearer {settings.openai_api_key}"
    return headers


def is_refusal(answer: str | None) -> bool:
    """답이 거절 문장("이 공고에서 확인되지 않았습니다")인가. 띄어쓰기는 무시한다."""
    compact = lambda s: re.sub(r"\s+", "", s or "")  # noqa: E731
    return compact(NOT_FOUND.rstrip(".")) in compact(answer)


def ask_llm(question: str, evidence: list[str], model: str | None = None) -> str | None:
    """LLM 답변. 실패하면 None (부르는 쪽이 공고 문장이나 기본 안내문으로 대신한다).
    model을 주면 그 모델(예: 직접 학습한 sLLM)을, 없으면 LLM_MODEL을 부른다."""
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    payload = {"model": model or settings.llm_model, "messages": build_messages(question, evidence), "max_tokens": MAX_TOKENS}
    for attempt in range(1, LLM_ATTEMPTS + 1):
        try:
            with httpx.Client(timeout=settings.llm_timeout_seconds) as client:
                response = client.post(url, headers=_headers(), json=payload)
                response.raise_for_status()
                choices = response.json().get("choices") or []
                if not choices:
                    logger.warning("LLM 응답에 답변이 없습니다.")
                    return None
                content = (choices[0].get("message") or {}).get("content") or ""
                return content.strip() or None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # 429(요청 과다)·5xx는 잠깐 뒤 다시 하면 되는 경우가 많다. 그 외(401 키 오류, 400·404 모델 없음 등)는 재시도해도 같다
            retryable = status == 429 or status >= 500
            logger.warning("LLM 호출 실패 HTTP %s (시도 %d/%d)", status, attempt, LLM_ATTEMPTS)
            if not retryable:
                return None
        except httpx.TimeoutException:
            logger.warning("LLM 호출 시간 초과 (시도 %d/%d)", attempt, LLM_ATTEMPTS)
        except (httpx.HTTPError, ValueError) as exc:  # 연결 오류(Ollama 꺼짐 등), 응답이 JSON이 아님
            logger.warning("LLM 호출 오류 %s (시도 %d/%d)", exc.__class__.__name__, attempt, LLM_ATTEMPTS)
            return None
        if attempt < LLM_ATTEMPTS:
            time.sleep(LLM_RETRY_WAIT_SECONDS)
    logger.warning("LLM 답변을 받지 못해 안내문으로 대신합니다.")
    return None
