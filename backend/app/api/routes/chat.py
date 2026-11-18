"""AI 상담 (5주차 산출물 범위: 공고 질문 챗봇).

POST /chat/   공고 질문. 실제 처리는 app/services/chat_graph.py의 LangGraph 그래프가 한다.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.schemas.chat import ChatIn, ChatOut
from app.services.chat_graph import run_chat

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post("/", response_model=ChatOut)
def chat(payload: ChatIn, db: Session = Depends(get_db)):
    return ChatOut(**run_chat(payload.question, payload.listing_id, db))
