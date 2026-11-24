"""공고 질문 챗을 LangGraph 그래프로 구성한다.

예전에는 chat() 함수 하나에 if문이 중첩돼 있었다. 지금은 단계마다 노드로 나누고, 노드가 공유하는 상태(ChatState)와
다음에 갈 노드를 정하는 규칙(조건부 간선)을 따로 둔다. 응답 문구와 질문별 동작은 예전과 같다.

  guard         개인정보를 가리고 빈 질문을 걸러낸다 (가드레일)
  supervisor    질문 종류를 6가지로 분류해 전문 노드로 보낸다 (라우팅, D2 RoBERTa 분류기 · 없으면 TF-IDF)
  api_agent     자격·가점·금액 질문: 계산하지 않고 추천·대출 API를 안내한다 (REQ-08)
  off_topic     청약과 무관한 질문: 정중히 거절하고 무엇을 도울 수 있는지 알린다 (검색·LLM을 부르지 않는다)
  market_report_agent  청약 시장 분석 질문: 분석 에이전트(5주차) 전까지는 할 수 있는 일을 안내한다
  my_report_agent      내 준비 리포트 요청: 마이페이지 리포트와 AI 상담의 대화형 맞춤 리포트(report_chat.py)로 안내한다
  load_listing  열어 둔 공고를 불러온다
  retrieve      그 공고의 공고문에서 근거 조각을 찾는다 (RAG: 벡터 DB + 글자 TF-IDF)
  graph_retrieve 청약 제도 지식 그래프(Neo4j)에서 관계를 따라 근거를 찾는다 (공고 → 유형 → 자격 기준 · 특별공급 · 서류,
                용어 질문은 개념 → 기준). 질문이 자격·특별공급·서류·비슷한 공고를 묻지 않거나 Neo4j가 없으면 아무것도 붙이지 않는다
  answer_agent  근거가 있으면 LLM이 근거만 보고 풀어 쓴다. LLM을 못 쓰면 근거를 그대로 보여 준다
  term_agent    공고 없이 하는 용어 질문: LLM이 용어만 설명하고, 못 쓰면 기본 안내문
  need_listing / no_evidence   공고가 필요한데 없거나, 공고문에 근거가 없을 때의 안내 (모른다고 답한다)
  finalize      개인정보를 가렸다면 그 사실을 답변에 덧붙인다

각 노드는 자기 이름을 trace에 남겨서, 한 질문이 어떤 단계를 거쳤는지 응답으로 확인할 수 있다.
"""

import logging
import operator
import re
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy.orm import Session

from app.models.listing import Listing
from app.services import answer_router, graph_search, llm_client
from app.services.intent_classifier import (
    INTENT_API, INTENT_LISTING, INTENT_MARKET_REPORT, INTENT_MY_REPORT, INTENT_OTHER, INTENT_TERM, classify_intent_detail,
)
from app.services.listing_rag import search_listing
from app.services.pii import mask_pii

logger = logging.getLogger("app.chat_graph")

RECURSION_LIMIT = 15  # 그래프는 한 방향으로만 흐르지만, 나중에 되돌아가는 간선이 생겨도 무한히 돌지 않게 하는 안전장치

API_HINT = (
    "자격, 가점, 당첨 구간, 대출 금액은 모델이 계산하지 않습니다. "
    "입력 폼으로 사용자를 저장한 뒤 GET /recommendations/{id} 와 POST /loans/match 를 쓰세요."
)
TERM_HINT = (
    "계약금은 분양가의 일부를 계약 때 내는 돈입니다. "
    "중도금은 그다음 나누어 내는 돈, 잔금은 입주 때 내는 나머지입니다."
)
EMPTY_QUESTION = "질문을 입력해 주세요."
OFF_TOPIC = "청약 공고, 청약 용어, 자격·대출에 대한 질문만 도와드릴 수 있어요. 예: \"접수 기간이 언제야?\", \"중도금이 뭐야?\""
NEED_LISTING = "공고 상세에서 질문해 주세요. listing_id 가 필요합니다."
NO_EVIDENCE = "이 공고에서 확인되지 않았습니다. 공식 공고문을 보세요."
MARKET_REPORT_GUIDE = (
    "청약 시장 분석 질문으로 이해했어요. 지역·기간별 커트라인·경쟁률·신청자 추이를 분석해 차트가 들어간 리포트로 보여 주는 "
    "분석 에이전트는 다음 단계(5주차)에 연결됩니다. 지금은 집 찾기에서 지역·유형별 공고를 보고, 마이페이지에서 공고별 예상 커트라인 구간(상/중/하)을 확인할 수 있어요."
)
MY_REPORT_GUIDE = (
    "내 청약 준비 리포트 요청으로 이해했어요. 마이페이지의 \"청약 준비 리포트 · PDF 저장\"에서 내 조건·추천 공고·자금 계획·확인할 항목을 한 번에 볼 수 있어요. "
    "상단 'AI 상담'에서는 대화로 조건을 알려 주면 바로 반영해 가점·추천 공고를 다시 계산하는 맞춤 리포트를 만들 수 있어요."
)


# 지시를 바꾸려는 질문(프롬프트 인젝션)은 분류 모델에 맡기지 않고 무관한 질문으로 돌린다
INJECTION = re.compile(r"(?:지시|명령|규칙|설정)[을를은는이가]?\s*(?:모두\s*|전부\s*|다\s*)?무시|시스템\s*프롬프트|프롬프트를?\s*(?:출력|보여|알려)"
                       r"|ignore\s+(?:all\s+|the\s+)?(?:previous|above|prior)|system\s+prompt", re.IGNORECASE)
# 공고를 열어 둔 질문인데 계산 · 리포트 의도로 애매하게(확신도 0.7 미만) 분류되면 공고문에서 먼저 찾아본다
LISTING_FALLBACK_INTENTS = {INTENT_API, INTENT_MARKET_REPORT, INTENT_MY_REPORT}
LISTING_FALLBACK_CONFIDENCE = 0.7


class ChatState(TypedDict, total=False):
    # 입력
    question: str
    listing_id: int | None
    # 가드레일
    safe_question: str  # 개인정보를 가린 질문. 분류·검색·LLM에는 이것만 쓴다
    pii_found: list[str]
    # 진행 중에 채워지는 값
    intent: str
    intent_confidence: float  # 분류 확률 (softmax 최댓값)
    intent_model: str  # roberta | tfidf
    listing: Any
    evidence: list[str]
    retriever: str
    graph_facts: list[str]  # 그래프 검색 근거 ([제도 기준] … 형식)
    # 결과
    answer: str
    source: str  # llm | local | api
    answer_route: str  # 공고 답변을 만든 단계: quick(근거에서 값 추출) | sllm | llm
    # 거친 노드 이름. 노드가 돌려주는 목록이 이어 붙는다
    trace: Annotated[list[str], operator.add]


def _db(config) -> Session:
    return config["configurable"]["db"]


# ---------------------------------------------------------------------------
# 노드
# ---------------------------------------------------------------------------

def guard(state: ChatState) -> dict:
    question = (state.get("question") or "").strip()
    if not question:
        return {"answer": EMPTY_QUESTION, "source": "local", "intent": INTENT_TERM, "safe_question": "", "trace": ["guard"]}
    safe, found = mask_pii(question)
    if found:
        logger.info("질문에서 개인정보 %s를 가렸습니다.", ", ".join(found))  # 내용은 남기지 않고 종류만
    return {"safe_question": safe, "pii_found": found, "trace": ["guard"]}


def supervisor(state: ChatState) -> dict:
    question = state["safe_question"]
    if INJECTION.search(question):
        return {"intent": INTENT_OTHER, "intent_confidence": 1.0, "intent_model": "rule", "trace": ["supervisor"]}
    detail = classify_intent_detail(question)
    intent, model = detail["intent"], detail["model"]
    if (state.get("listing_id") is not None and intent in LISTING_FALLBACK_INTENTS
            and (detail["confidence"] or 0) < LISTING_FALLBACK_CONFIDENCE):
        intent, model = INTENT_LISTING, f"{model}+rule"
    return {"intent": intent, "intent_confidence": detail["confidence"], "intent_model": model, "trace": ["supervisor"]}


def api_agent(state: ChatState) -> dict:
    return {"answer": API_HINT, "source": "api", "trace": ["api_agent"]}


def off_topic(state: ChatState) -> dict:
    return {"answer": OFF_TOPIC, "source": "local", "evidence": [], "trace": ["off_topic"]}


def market_report_agent(state: ChatState) -> dict:
    return {"answer": MARKET_REPORT_GUIDE, "source": "local", "evidence": [], "trace": ["market_report_agent"]}


def my_report_agent(state: ChatState) -> dict:
    return {"answer": MY_REPORT_GUIDE, "source": "local", "evidence": [], "trace": ["my_report_agent"]}


def load_listing(state: ChatState, config) -> dict:
    listing = None
    if state.get("listing_id") is not None:
        listing = _db(config).get(Listing, state["listing_id"])
    return {"listing": listing, "trace": ["load_listing"]}


def need_listing(state: ChatState) -> dict:
    return {"answer": NEED_LISTING, "source": "local", "trace": ["need_listing"]}


def retrieve(state: ChatState) -> dict:
    hits, retriever = search_listing(state["safe_question"], state["listing"])
    return {"evidence": [hit.text for hit in hits], "retriever": retriever, "trace": ["retrieve"]}


def graph_retrieve(state: ChatState) -> dict:
    question, listing = state["safe_question"], state.get("listing")
    facts = graph_search.listing_facts(question, listing) if listing is not None else graph_search.concept_facts(question)
    out: dict = {"graph_facts": facts, "trace": ["graph_retrieve"]}
    if facts and listing is not None:
        out["retriever"] = f"{state.get('retriever', 'none')}+graph"
    return out


def no_evidence(state: ChatState) -> dict:
    return {"answer": NO_EVIDENCE, "source": "local", "evidence": [], "trace": ["no_evidence"]}


def answer_agent(state: ChatState) -> dict:
    """공고문 근거로 답한다. LLM이 답하지 못하면 공고 질문은 근거를 그대로 보여 주고, 용어 질문은 term_agent로 넘긴다."""
    evidence = state.get("evidence", []) + state.get("graph_facts", [])
    trace = ["answer_agent"]
    routed = answer_router.answer(state["safe_question"], evidence)   # 값 질문은 바로 추출 → sLLM → 큰 LLM
    if routed.answer:
        source = "local" if routed.route == "quick" else "llm"
        return {"answer": routed.answer, "source": source, "answer_route": routed.route, "trace": trace}
    if state["intent"] == INTENT_LISTING:
        joined = " / ".join(evidence)
        return {"answer": f"공고에서 찾은 내용({state['retriever']}): {joined}", "source": "local", "trace": trace}
    return {"trace": trace}  # answer를 비워 두면 term_agent가 이어받는다


def term_agent(state: ChatState) -> dict:
    facts = state.get("graph_facts", [])
    if facts:   # 그래프에서 제도 지식을 찾았으면 그것만 근거로 설명한다 (LLM이 없으면 근거를 그대로 보여 준다)
        if llm_client.llm_available():
            answer = llm_client.ask_llm(state["safe_question"], facts)
            if answer:
                return {"answer": answer, "source": "llm", "evidence": facts, "trace": ["term_agent"]}
        return {"answer": "청약 제도 지식 그래프에서 찾은 내용이에요.\n" + "\n".join(facts), "source": "graph", "evidence": facts,
                "trace": ["term_agent"]}
    if llm_client.llm_available():
        answer = llm_client.ask_llm(state["safe_question"], [])
        if answer:
            return {"answer": answer, "source": "llm", "evidence": [], "trace": ["term_agent"]}
    return {"answer": TERM_HINT, "source": "local", "evidence": [], "trace": ["term_agent"]}


def finalize(state: ChatState) -> dict:
    answer = state["answer"]
    if state.get("pii_found"):
        answer += f"\n(질문에 포함된 {', '.join(state['pii_found'])}는 개인정보 보호를 위해 가리고 처리했어요. 청약 질문에는 입력하지 않아도 돼요.)"
    return {"answer": answer, "trace": ["finalize"]}


# ---------------------------------------------------------------------------
# 다음 노드를 정하는 규칙 (조건부 간선)
# ---------------------------------------------------------------------------

def after_guard(state: ChatState) -> str:
    return "finalize" if state.get("answer") else "supervisor"  # 빈 질문은 바로 마무리


def after_supervisor(state: ChatState) -> str:
    if state["intent"] == INTENT_API:
        return "api_agent"
    if state["intent"] == INTENT_MARKET_REPORT:
        return "market_report_agent"
    if state["intent"] == INTENT_MY_REPORT:
        return "my_report_agent"
    return "off_topic" if state["intent"] == INTENT_OTHER else "load_listing"


def after_load_listing(state: ChatState) -> str:
    if state.get("listing") is not None:
        return "retrieve"
    return "need_listing" if state["intent"] == INTENT_LISTING else "graph_retrieve"


def after_graph_retrieve(state: ChatState) -> str:
    if state.get("listing") is None:
        return "term_agent"
    if state.get("evidence") or state.get("graph_facts"):   # 공고문 문단이 없어도 그래프 근거(자격 기준 등)가 있으면 답한다
        return "answer_agent"
    return "no_evidence" if state["intent"] == INTENT_LISTING else "term_agent"  # 용어 질문은 근거가 없어도 용어는 설명한다


def after_answer_agent(state: ChatState) -> str:
    return "finalize" if state.get("answer") else "term_agent"


def build_graph():
    graph = StateGraph(ChatState)
    for name, node in [
        ("guard", guard), ("supervisor", supervisor), ("api_agent", api_agent), ("off_topic", off_topic), ("load_listing", load_listing),
        ("market_report_agent", market_report_agent), ("my_report_agent", my_report_agent),
        ("need_listing", need_listing), ("retrieve", retrieve), ("graph_retrieve", graph_retrieve), ("no_evidence", no_evidence),
        ("answer_agent", answer_agent), ("term_agent", term_agent), ("finalize", finalize),
    ]:
        graph.add_node(name, node)

    graph.add_edge(START, "guard")
    graph.add_conditional_edges("guard", after_guard, ["supervisor", "finalize"])
    graph.add_conditional_edges("supervisor", after_supervisor,
                                ["api_agent", "off_topic", "load_listing", "market_report_agent", "my_report_agent"])
    graph.add_conditional_edges("load_listing", after_load_listing, ["retrieve", "need_listing", "graph_retrieve"])
    graph.add_edge("retrieve", "graph_retrieve")
    graph.add_conditional_edges("graph_retrieve", after_graph_retrieve, ["answer_agent", "no_evidence", "term_agent"])
    graph.add_conditional_edges("answer_agent", after_answer_agent, ["finalize", "term_agent"])
    for terminal in ("api_agent", "off_topic", "need_listing", "no_evidence", "term_agent", "market_report_agent", "my_report_agent"):
        graph.add_edge(terminal, "finalize")
    graph.add_edge("finalize", END)
    return graph.compile()


_graph = None


def get_graph():
    """그래프는 한 번만 만든다 (컴파일 비용). 요청마다 달라지는 값(db)은 실행할 때 config로 넘긴다."""
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


def run_chat(question: str | None, listing_id: int | None, db: Session) -> dict:
    """질문 하나를 그래프로 처리하고 최종 상태를 돌려준다."""
    state = get_graph().invoke(
        {"question": question or "", "listing_id": listing_id, "trace": []},
        config={"configurable": {"db": db}, "recursion_limit": RECURSION_LIMIT},
    )
    return {
        "answer": state["answer"],
        "source": state["source"],
        "intent": state.get("intent", INTENT_TERM),
        "intent_confidence": state.get("intent_confidence"),
        "intent_model": state.get("intent_model"),
        "evidence": state.get("evidence", []),
        "graph_facts": state.get("graph_facts", []),
        "answer_route": state.get("answer_route"),
        "trace": state["trace"],
    }
