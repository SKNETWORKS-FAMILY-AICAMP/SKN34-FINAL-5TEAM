from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수 기반 설정. .env 파일에서 값을 읽어온다."""

    model_config = SettingsConfigDict(env_file=".env")

    app_env: str = "local"
    log_level: str = "INFO"  # DEBUG / INFO / WARNING / ERROR
    cors_origins: str = "http://localhost:3000"  # 브라우저에서 이 API를 부를 수 있는 주소 (쉼표로 구분)
    database_url: str = "postgresql+psycopg2://cheongyak:cheongyak@localhost:5432/cheongyak"
    applyhome_api_key: str = ""
    lh_api_key: str = ""  # LH API를 다른 공공데이터포털 계정에서 승인받았을 때. 비어 있으면 applyhome_api_key 사용
    fine_api_key: str = ""
    openai_api_key: str = ""
    # OpenAI와 같은 형식의 채팅 API 주소. Ollama(로컬)는 http://localhost:11434/v1 이고 키가 없어도 된다
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    # 공고 답변 순서: 값 질문은 근거에서 바로 추출 → (설정 시) 직접 학습한 sLLM → 거절하면 LLM_MODEL. 비우면 sLLM 단계 없이 LLM_MODEL만
    llm_fast_model: str = ""   # 예: cheongyak-sllm (backend/sllm/README.md)
    quick_answer_enabled: bool = True   # 전화번호·금액·날짜·서류 질문을 LLM 없이 근거에서 바로 답한다
    llm_timeout_seconds: float = 30.0  # 로컬 CPU 모델은 한 답에 수십 초가 걸려서 .env에서 늘린다
    # fastembed 임베딩 모델 이름. 비우면 벡터 검색을 끄고 공고 필드 검색만 쓴다.
    # 평가(docs의 RAG 결과보고서)로 고른 모델이다. 모델을 바꾸면 벡터 DB를 --force로 다시 만들고 기준값도 다시 정해야 한다
    rag_embedding_model: str = "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"
    vector_db_path: str = ""  # 벡터 DB 저장 폴더. 비우면 backend/data/vectordb (Docker에서는 compose가 /vectordb 볼륨을 지정)
    # 매일 색인 뒤 '접수 마감 후 N일 지난 공고'의 조각을 벡터 DB에서 지운다. 0이면 끔 (원문은 그대로라 언제든 다시 색인 가능)
    vector_prune_days: int = 0
    kakao_rest_api_key: str = ""  # 주소 → 좌표 (카카오 로컬) · 카카오 로그인 client_id로도 쓴다
    # 카카오 지도·로드뷰(브라우저용 JavaScript 키). 원래 화면에 공개되는 키이고, 카카오 개발자 콘솔에 등록한 도메인에서만 동작한다.
    # 비우면 공고 상세의 로드뷰를 쓰지 않는다.
    # .env에는 KAKAO_JAVASCRIPT_KEY 이름으로 넣는 게 기본이고, 예전에 넣은 Java_Script_KEY 이름도 읽는다
    kakao_javascript_key: str = Field(default="", validation_alias=AliasChoices("kakao_javascript_key", "java_script_key"))
    kakao_oauth_redirect_uri: str = "http://localhost:8000/auth/kakao/callback"
    naver_client_id: str = ""
    naver_client_secret: str = ""
    naver_oauth_redirect_uri: str = "http://localhost:8000/auth/naver/callback"
    google_client_id: str = ""
    google_client_secret: str = ""
    google_oauth_redirect_uri: str = "http://localhost:8000/auth/google/callback"
    # 통신3사 PASS 휴대폰번호 로그인 (developers.passlogin.com). URL은 발급 문서에 맞게 바꿀 수 있다
    pass_client_id: str = ""
    pass_client_secret: str = ""
    pass_oauth_redirect_uri: str = "http://localhost:8000/auth/pass/callback"
    pass_authorize_url: str = "https://id.passlogin.com/oauth2/v1/authorize"
    pass_token_url: str = "https://id.passlogin.com/oauth2/v1/token"
    pass_userinfo_url: str = "https://id.passlogin.com/oauth2/v1/userinfo"
    frontend_url: str = "http://localhost:3000"  # OAuth 후 돌아갈 프론트 주소
    oauth_state_secret: str = "change-me-in-production"
    odsay_api_key: str = ""  # 대중교통 경로 (ODsay LAB, 서버용 키)
    # Neo4j 그래프 DB (청약 제도 지식 그래프). 비우면 그래프 검색 없이 동작. Docker에서는 compose가 bolt://neo4j:7687 을 넣는다
    neo4j_uri: str = ""
    neo4j_user: str = "neo4j"
    neo4j_password: str = "cheongyak-graph"
    neo4j_database: str = ""   # 비우면 기본 DB (neo4j)
    graph_auto_build: bool = True   # 서버 시작 때 그래프가 비어 있으면 백그라운드에서 한 번 전체 적재
    graph_sync_days: int = 30   # 매일 수집 뒤: 최근 N일 안에 마감(또는 공고)된 공고만 다시 적재
    graph_prune_days: int = 0   # 마감 후 N일 지난 공고 노드를 매일 정리 (0 = 끔, 과거 커트라인 비교에 쓰므로 기본은 남겨 둔다)
    intent_model: str = "auto"  # 질문 분류 모델: auto(학습된 RoBERTa가 있으면 RoBERTa) | roberta | tfidf
    google_translate_api_key: str = ""  # 영어 화면에서 공고명·주소 등 서버 데이터 번역 (Google Cloud Translation, 서버용 키). 비우면 번역 안 함


settings = Settings()
