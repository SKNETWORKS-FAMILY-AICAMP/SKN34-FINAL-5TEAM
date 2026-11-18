"""공고 답변 순서: 값 질문 바로 추출 → sLLM → 거절하면 큰 LLM."""

import pytest

from app.core.config import settings
from app.services import answer_router, llm_client, quick_answer

PHONE = "궁금한 사항은 LH 콜센터 1600-1004 로 문의하시기 바랍니다."
ASSET = "총자산 합산기준 34,500만원 이하인 세대"
CAR = "자동차 가액 기준 4,542만원 이하인 경우"
CONTRACT = "계약 체결 기간: 2027. 2. 23 ~ 2027. 2. 25"
DOCS = "제출서류: 주민등록표등본, 가족관계증명서, 혼인관계증명서를 준비하십시오."
OTHER = "단지 내 커뮤니티 시설 안내"


@pytest.mark.parametrize("question,kind", [
    ("문의할 수 있는 전화번호가 뭐야?", "문의번호"), ("총자산 기준은 얼마야?", "총자산"), ("자동차 가액 기준은 얼마야?", "자동차"),
    ("당첨자 발표는 언제 해?", "발표일"), ("계약 체결 기간이 언제야?", "계약기간"), ("신청 접수 기간이 언제야?", "접수기간"),
    ("신청할 때 제출해야 하는 서류가 뭐야?", "제출서류"), ("신청 자격이 어떻게 돼?", None), ("단지 내 수영장이 있어?", None),
])
def test_question_type(question, kind):
    assert quick_answer.question_type(question) == kind


def test_quick_answer_cites_the_evidence_it_used():
    assert quick_answer.try_answer("문의 전화번호 알려줘", [OTHER, PHONE]) == "문의 전화번호는 1600-1004예요 [2]."
    assert quick_answer.try_answer("총자산 기준은 얼마야?", [ASSET]) == "총자산 기준은 34,500만원 이하예요 [1]."
    assert quick_answer.try_answer("자동차 가액 기준은 얼마야?", [ASSET, CAR]) == "자동차 가액 기준은 4,542만원 이하예요 [2]."
    assert quick_answer.try_answer("계약 체결 기간이 언제야?", [CONTRACT]) == "계약은 2027. 2. 23부터 진행해요 [1]."
    docs = quick_answer.try_answer("제출 서류가 뭐야?", [OTHER, DOCS])
    assert docs.startswith("제출서류는 ") and "[2]" in docs


def test_quick_answer_never_invents_a_value():
    assert quick_answer.try_answer("총자산 기준은 얼마야?", [OTHER, PHONE]) is None   # 근거에 값이 없으면 LLM에 넘긴다
    assert quick_answer.try_answer("신청 자격이 어떻게 돼?", [ASSET]) is None        # 값 질문이 아니면 LLM에 넘긴다
    assert quick_answer.try_answer("총자산 기준은 얼마야?", []) is None


@pytest.fixture
def llm(monkeypatch):
    calls, answers = [], {}

    def fake(question, evidence, model=None):
        calls.append(model or "main")
        return answers.get(model or "main")

    monkeypatch.setattr(llm_client, "ask_llm", fake)
    monkeypatch.setattr(llm_client, "llm_available", lambda: True)
    monkeypatch.setattr(settings, "quick_answer_enabled", True)
    monkeypatch.setattr(settings, "llm_fast_model", "cheongyak-sllm")
    return calls, answers


def test_value_question_skips_every_llm(llm):
    calls, _ = llm
    out = answer_router.answer("문의할 수 있는 전화번호가 뭐야?", [PHONE])
    assert (out.route, calls) == ("quick", [])


def test_sllm_answer_is_used_when_it_answers(llm):
    calls, answers = llm
    answers["cheongyak-sllm"] = "신청자격은 무주택세대구성원이에요 [1]."
    out = answer_router.answer("신청 자격이 어떻게 돼?", [OTHER])
    assert (out.route, calls) == ("sllm", ["cheongyak-sllm"])


def test_sllm_refusal_falls_back_to_the_large_model(llm):
    calls, answers = llm
    answers["cheongyak-sllm"] = llm_client.NOT_FOUND
    answers["main"] = "신청자격은 공고문 2장에 있어요 [1]."
    out = answer_router.answer("신청 자격이 어떻게 돼?", [OTHER])
    assert (out.route, out.answer, calls) == ("llm", answers["main"], ["cheongyak-sllm", "main"])


def test_large_model_failure_keeps_the_sllm_refusal(llm):
    _, answers = llm
    answers["cheongyak-sllm"] = llm_client.NOT_FOUND
    out = answer_router.answer("신청 자격이 어떻게 돼?", [OTHER])
    assert (out.route, out.answer) == ("sllm", llm_client.NOT_FOUND)


def test_without_fast_model_only_the_large_model_is_called(llm, monkeypatch):
    calls, answers = llm
    monkeypatch.setattr(settings, "llm_fast_model", "")
    answers["main"] = "답 [1]"
    assert answer_router.answer("신청 자격이 어떻게 돼?", [OTHER]).route == "llm" and calls == ["main"]


def test_is_refusal_ignores_spacing():
    assert llm_client.is_refusal("이 공고에서 확인되지 않았습니다.") and llm_client.is_refusal("이 공고에서 확인되지  않았습니다")
    assert not llm_client.is_refusal("총자산 기준은 34,500만원 이하예요 [1].")
