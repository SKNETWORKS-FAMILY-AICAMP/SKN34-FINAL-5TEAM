import httpx
import pytest

from app.services import llm_client
from scripts.eval_llm_answers import answer_matches, is_refusal, spread

OLLAMA = "http://localhost:11434/v1"
OPENAI = "https://api.openai.com/v1"


@pytest.fixture
def cfg(monkeypatch):
    def set_(base_url=OLLAMA, model="exaone3.5:7.8b", key=""):
        monkeypatch.setattr(llm_client.settings, "llm_base_url", base_url)
        monkeypatch.setattr(llm_client.settings, "llm_model", model)
        monkeypatch.setattr(llm_client.settings, "openai_api_key", key)
    return set_


def test_local_server_needs_no_key(cfg):
    cfg(OLLAMA, key="")
    assert llm_client.llm_available() is True


def test_openai_needs_a_key(cfg):
    cfg(OPENAI, model="gpt-4o-mini", key="")
    assert llm_client.llm_available() is False
    cfg(OPENAI, model="gpt-4o-mini", key="sk-x")
    assert llm_client.llm_available() is True


def test_empty_model_turns_llm_off(cfg):
    cfg(OLLAMA, model="")
    assert llm_client.llm_available() is False


class _Capture:
    sent: dict = {}

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        _Capture.sent = {"url": url, "headers": headers, "json": json}
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"choices": [{"message": {"content": " 답변 [1] "}}]}, request=request)


def test_local_call_has_no_auth_header_and_uses_configured_model(cfg, monkeypatch):
    cfg(OLLAMA + "/", key="sk-should-not-leak")  # 키가 있어도 OpenAI가 아닌 곳에는 보내지 않는다
    monkeypatch.setattr(llm_client.httpx, "Client", _Capture)
    assert llm_client.ask_llm("질문", ["근거"]) == "답변 [1]"
    assert _Capture.sent["url"] == "http://localhost:11434/v1/chat/completions"
    assert "Authorization" not in _Capture.sent["headers"]
    assert _Capture.sent["json"]["model"] == "exaone3.5:7.8b"


def test_openai_call_sends_bearer_key(cfg, monkeypatch):
    cfg(OPENAI, model="gpt-4o-mini", key="sk-x")
    monkeypatch.setattr(llm_client.httpx, "Client", _Capture)
    llm_client.ask_llm("질문", [])
    assert _Capture.sent["headers"]["Authorization"] == "Bearer sk-x"


def test_evidence_is_numbered_and_citation_is_requested():
    system, user = llm_client.build_messages("접수 기간은?", ["접수는 10.13부터", "문의 1600-1004"])
    assert "[1] 접수는 10.13부터" in user["content"] and "[2] 문의 1600-1004" in user["content"]
    assert "[1]" in system["content"] and llm_client.NOT_FOUND in system["content"]


def test_term_question_has_no_evidence_block():
    messages = llm_client.build_messages("중도금이 뭐야?", [])
    assert messages[-1]["content"] == "중도금이 뭐야?" and "공고 문장" not in messages[-1]["content"]


# ---- 평가 스크립트의 채점 규칙 ----

def test_answer_matching_ignores_spacing_and_date_format():
    assert answer_matches("1600-1004", "문의는 1600 - 1004 로 하세요 [1]")
    assert answer_matches("2026.10.13", "2026년 10월 13일부터입니다 [1]")
    assert not answer_matches("2026.10.13", "10월 14일부터입니다")
    assert answer_matches("2026.08.18", "계약은 2026년 8월 18일부터예요")   # 앞자리 0이 없어도 같은 날짜
    assert not answer_matches("2026.01.20", "발표는 2026년 10월 16일이에요")
    assert not answer_matches("3층", "4층입니다")  # 숫자가 짧으면 숫자만으로 맞다고 하지 않는다
    assert answer_matches("45,420,000원", "자동차 가액 기준은 4,542만원 이하예요 [2].")   # 같은 금액을 다른 단위로
    assert answer_matches("3억 6,200만원", "총자산 기준은 36,200만원 이하예요 [1].")
    assert not answer_matches("270,000,000원", "총자산 기준은 245,000,000원 이하예요 [1].")


def test_refusal_detection():
    assert is_refusal("이 공고에서 확인되지 않았습니다. [1]")
    assert not is_refusal("접수는 10월 13일부터입니다 [1]")


def test_spread_picks_evenly():
    assert spread(list(range(10)), 3) == [0, 3, 6]
    assert spread([1, 2], None) == [1, 2]
