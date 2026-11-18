from pydantic import BaseModel, Field


class ChatIn(BaseModel):
    question: str = Field(max_length=2000)
    listing_id: int | None = None


class ChatOut(BaseModel):
    answer: str
    source: str  # llm | local | api | graph
    intent: str  # listing | term | api | market_report | my_report | other
    intent_confidence: float | None = None  # 분류 확률 (0~1)
    intent_model: str | None = None  # roberta (D2 딥러닝) | tfidf (대체)
    evidence: list[str] = []
    graph_facts: list[str] = []  # Neo4j 청약 제도 지식 그래프에서 찾은 근거 (자격 기준 · 특별공급 · 서류 · 비슷한 공고)
    answer_route: str | None = None  # 공고 답변을 만든 단계: quick(근거에서 값 바로 추출) | sllm(직접 학습한 모델) | llm(큰 LLM)
    trace: list[str] = []  # 이 질문이 거친 그래프 노드 순서 (예: guard, supervisor, load_listing, retrieve, graph_retrieve, answer_agent, finalize)


class ReportChatIn(BaseModel):
    """대화형 맞춤 리포트: 메시지 하나. message 가 비어 있으면 지금 리포트와 첫 질문만 돌려준다."""

    user_id: int
    message: str = Field(default="", max_length=1000)
    expecting: str | None = Field(default=None, max_length=30)  # 바로 앞에서 챗봇이 물은 항목 (짧은 대답 해석용)
    answered: list[str] = Field(default_factory=list, max_length=20)  # 대화에서 '모르겠어요'로 넘긴 항목
    groups: list[str] | None = None  # 관심 주거 유형 (공공분양·민간분양·공공임대·민간임대)
    listing_id: int | None = None  # (예전 방식) 고른 공고 하나
    listing_ids: list[int] = Field(default_factory=list, max_length=30)  # 고른 공고 (2개 이상이면 비교, 30개는 서버 안전장치)


class ReportChatOut(BaseModel):
    answer: str
    mode: str  # open | update | skip | unclear | report | compare | qa
    intent: str
    intent_confidence: float | None = None
    intent_model: str | None = None
    applied: list[dict] = []  # 이번 메시지에서 알아듣고 반영한 조건 [{slot, label}]
    evidence: list[str] = []
    answered: list[str] = []
    groups: list[str] = []
    report: dict  # report_builder.build_report 결과
    next_question: dict | None = None  # {key, label, question, options}
    trace: list[str] = []
    profile: dict  # 반영 뒤 프로필 (화면의 진단 답변을 맞추는 데 쓴다)
