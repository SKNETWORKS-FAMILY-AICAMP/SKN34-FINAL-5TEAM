"""공고 근거 답변을 가장 빠른 방법부터 차례로 시도한다 (정확도는 유지하고 응답 시간을 줄이기 위해).

  1. quick   값 질문(전화번호·금액·날짜·서류)은 근거에서 값을 바로 뽑아 답한다. LLM을 부르지 않아 1초 이내
  2. sllm    LLM_FAST_MODEL(직접 학습한 1.5B sLLM)이 답한다. CPU에서 약 25초
  3. llm     sLLM이 거절했거나 답하지 못하면 LLM_MODEL(EXAONE 7.8B 등)이 다시 답한다

세 단계 모두 같은 근거만 보고 답하고, 근거에 답이 없으면 거절한다. 어느 단계가 답했는지는 route로 돌려준다.
"""

from dataclasses import dataclass

from app.core.config import settings
from app.services import llm_client, quick_answer


@dataclass
class RoutedAnswer:
    answer: str | None
    route: str  # quick | sllm | llm | none


def answer(question: str, evidence: list[str]) -> RoutedAnswer:
    if settings.quick_answer_enabled:
        quick = quick_answer.try_answer(question, evidence)
        if quick:
            return RoutedAnswer(quick, "quick")
    if not llm_client.llm_available():
        return RoutedAnswer(None, "none")

    fast = None
    if settings.llm_fast_model:
        fast = llm_client.ask_llm(question, evidence, model=settings.llm_fast_model)
        if fast and not llm_client.is_refusal(fast):
            return RoutedAnswer(fast, "sllm")

    main = llm_client.ask_llm(question, evidence)
    if main:
        return RoutedAnswer(main, "llm")
    return RoutedAnswer(fast, "sllm") if fast else RoutedAnswer(None, "none")  # 큰 모델이 실패하면 sLLM의 거절을 그대로
