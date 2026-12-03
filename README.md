<div align="center">

# All in Home

내 조건으로 넣을 수 있는 청약과, 그 집에 필요한 돈을 한 번에 보여 주는 맞춤 청약·대출 서비스

**한국어** · [English](README.en.md)

</div>

SK네트웍스 Family AI 캠프 34기 5팀 · 청약돼?! · 2026.10.19 ~ 12.08

![All in Home 시연 영상](all-in-home-demo.gif)

## 1. 프로젝트 개요

- **서비스 목적:** 1분 진단으로 청약 자격 · 당첨 가능성 · 필요 자금을 한 번에 확인 (청약을 처음 준비하는 무주택자 대상)
- **주요 기능:** 청약 진단, 맞춤 공고 추천, AI 리포트(공고 비교 · 자금 계획), AI 상담 챗봇
- **기술 스택:** FastAPI · PostgreSQL · Chroma · Neo4j · LangGraph · Ollama(EXAONE 3.5, 자체 sLLM) · Vanilla JS · Docker Compose

## 2. 설치 및 실행 방법

```bash
git clone https://github.com/JiYoon241111/cheongyak-archive.git
cd cheongyak-archive
cp backend/.env.example backend/.env          # API 키 입력 (아래 표)
docker compose --profile llm up -d --build    # DB · 백엔드 · 화면 · LLM 실행
```

- 화면 `http://localhost:3000` · API 문서 `http://localhost:8000/docs`
- 가상환경 · 패키지 설치는 Docker 이미지 안에서 자동으로 됩니다. Docker 없이 실행하려면 `python -m venv .venv` → `pip install -r backend/requirements.txt` → `cd backend && uvicorn app.main:app`

| 환경 변수 | 용도 |
|---|---|
| `APPLYHOME_API_KEY` · `LH_API_KEY` · `FINE_API_KEY` | 공공 데이터 · 대출 상품 수집 |
| `KAKAO_JAVASCRIPT_KEY` | 지도 |
| `AUTH_SECRET` | 로그인 토큰 |
| `LLM_BASE_URL` · `LLM_MODEL` · `LLM_FAST_MODEL` | 로컬 LLM (Ollama) |

## 3. 시스템 구조

- **Frontend:** Vanilla JS 화면 → REST API 호출
- **Backend:** FastAPI → 계산 · 추천 서비스, LangGraph 상담 에이전트
- **LLM 연동:** 질문 의도 분류 → 근거 검색 → 근거만 넣어 Ollama에 답변 요청 (금액 · 자격 · 확률은 코드가 계산)
- **DB:** PostgreSQL(공고 · 당첨 결과 · 사용자), Chroma(공고문 벡터 · RAG), Neo4j(청약 제도 지식 그래프)

## 4. 주요 기능

| 기능 | 내용 |
|---|---|
| 챗봇 / 질의응답 | 공고문 · 제도 질문에 근거와 함께 답변, 근거가 없으면 거절 |
| 콘텐츠 생성 | AI 리포트(공고 비교 · 자금 계획), 시장 분석 리포트, PDF 저장 |
| 추천 시스템 | 가점 · 자격 · 당첨 가능성으로 공고 추천, 대출 조합 추천 |
| 사용자 기능 | 로그인, 진단 기록, 관심 공고, 일정 알림 |

## 5. 핵심 모듈

| 모듈 | 역할 | 위치 (`backend/app/`) |
|---|---|---|
| LLM 처리 | 의도 분류 · 답변 생성 | `services/chat_graph.py`, `answer_router.py` |
| RAG / 검색 | 공고문 Hybrid 검색, 지식 그래프 검색 | `services/listing_rag.py`, `graph_search.py` |
| 데이터 처리 | 공공 API 수집 · 공고문 분석 | `data_pipeline/` |
| 사용자 관리 | 가입 · 로그인 · 진단 기록 | `core/auth.py`, `api/routes/users.py` |

## 6. 데이터 처리 흐름

```text
사용자 질문 → 의도 분류 → DB 검색 / RAG (PostgreSQL · Chroma · Neo4j) → LLM 답변 생성 → 근거와 함께 반환
```

## 7. 소스코드 제출 안내

- **GitHub:** https://github.com/JiYoon241111/cheongyak-archive (`main`)
- **실행 파일:** `backend/app/main.py`(서버), `frontend/public/prototype/index.html`(화면), `docker-compose.yml`(전체 실행)

```text
backend/app/   api(라우터) · services(계산 · AI) · data_pipeline(수집) · models(DB)
frontend/      서비스 화면
docs/          설계 · 결과 문서
```

## 8. 결과 및 한계

- **구현 결과:** 진단 → 추천 → AI 리포트 → 상담 → 알림까지 실제 서버 · DB와 연동해 동작
- **성능:** 질문 분류 정확도 95.8%, 공고문 검색 Hit@5 82.5%, 답변 근거 충실도 100%, 평균 응답 54.1초
- **개선 필요:** GPU 없이 LLM 응답이 느림, 당첨 가능성은 참고값(특별공급 · 추첨제 미반영)
