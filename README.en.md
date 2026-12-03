<div align="center">

# All in Home

A personalised housing-subscription and loan service that shows the listings you can apply for — and the money each home needs

[한국어](README.md) · **English**

</div>

SK Networks Family AI Camp cohort 34, Team 5 · Cheongyakdwae?! · 2026-10-19 to 12-08

![All in Home demo](all-in-home-demo.gif)

## 1. Project overview

- **Purpose:** a one-minute check shows eligibility, chance of winning and the money needed (for first-time, homeless applicants)
- **Main features:** eligibility check, listing recommendations, AI report (listing comparison · funding plan), AI chat
- **Tech stack:** FastAPI · PostgreSQL · Chroma · Neo4j · LangGraph · Ollama (EXAONE 3.5, our own sLLM) · Vanilla JS · Docker Compose

## 2. Installation and running

```bash
git clone https://github.com/JiYoon241111/cheongyak-archive.git
cd cheongyak-archive
cp backend/.env.example backend/.env          # add API keys (table below)
docker compose --profile llm up -d --build    # DB · backend · web · LLM
```

- Web `http://localhost:3000` · API docs `http://localhost:8000/docs`
- The virtual environment and packages are installed inside the Docker images. Without Docker: `python -m venv .venv` → `pip install -r backend/requirements.txt` → `cd backend && uvicorn app.main:app`

| Environment variable | Used for |
|---|---|
| `APPLYHOME_API_KEY` · `LH_API_KEY` · `FINE_API_KEY` | Public data and loan products |
| `KAKAO_JAVASCRIPT_KEY` | Maps |
| `AUTH_SECRET` | Login tokens |
| `LLM_BASE_URL` · `LLM_MODEL` · `LLM_FAST_MODEL` | Local LLM (Ollama) |

## 3. System architecture

- **Frontend:** Vanilla JS screens → REST API
- **Backend:** FastAPI → calculation and recommendation services, LangGraph chat agents
- **LLM integration:** intent classification → evidence search → only that evidence is sent to Ollama (amounts, eligibility and probabilities are computed in code)
- **DB:** PostgreSQL (listings · past results · users), Chroma (notice vectors · RAG), Neo4j (knowledge graph of the rules)

## 4. Main features

| Feature | Details |
|---|---|
| Chatbot / Q&A | Answers about notices and rules with evidence; declines when none is found |
| Content generation | AI report (comparison · funding plan), market report, PDF export |
| Recommendation | Listings by score, eligibility and chance of winning; loan mixes |
| User features | Login, check history, saved listings, schedule alerts |

## 5. Core modules

| Module | Role | Location (`backend/app/`) |
|---|---|---|
| LLM processing | Intent classification · answer generation | `services/chat_graph.py`, `answer_router.py` |
| RAG / search | Hybrid notice search, knowledge-graph search | `services/listing_rag.py`, `graph_search.py` |
| Data processing | Public API collection · notice analysis | `data_pipeline/` |
| User management | Sign-up · login · check history | `core/auth.py`, `api/routes/users.py` |

## 6. Data flow

```text
User question → intent classification → DB search / RAG (PostgreSQL · Chroma · Neo4j) → LLM answer → returned with evidence
```

## 7. Source code

- **GitHub:** https://github.com/JiYoon241111/cheongyak-archive (`main`)
- **Entry points:** `backend/app/main.py` (server), `frontend/public/prototype/index.html` (web), `docker-compose.yml` (everything)

```text
backend/app/   api (routes) · services (calculation · AI) · data_pipeline (collection) · models (DB)
frontend/      web screens
docs/          design and result documents
```

## 8. Results and limitations

- **Results:** check → recommendation → AI report → chat → alerts all run against the real server and DB
- **Performance:** intent accuracy 95.8%, notice search Hit@5 82.5%, answer faithfulness 100%, average response 54.1 s
- **To improve:** LLM answers are slow without a GPU; the chance of winning is a reference value (special supply and lotteries not covered)
