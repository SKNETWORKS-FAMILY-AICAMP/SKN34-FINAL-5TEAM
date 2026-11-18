"""마감·취소된 공고의 조각을 벡터 DB에서 정리한다. 기본은 미리 보기(지우지 않음).

  미리 보기   python -m scripts.prune_vector_index --days 90
  실제 삭제   python -m scripts.prune_vector_index --days 90 --apply

지우는 것은 벡터 DB의 조각뿐이다. 공고문 원문(notice_documents)은 그대로라 필요하면 다시 색인할 수 있다.
매일 수집 뒤 자동으로 하려면 backend/.env 에 VECTOR_PRUNE_DAYS=90 을 넣는다 (기본 0 = 끔).
"""

import argparse
import json

from app.core.config import settings
from app.core.logging_setup import setup_logging
from app.services.notice_indexer import prune_index

if __name__ == "__main__":
    setup_logging(settings.log_level)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--days", type=int, default=90, help="접수 마감 후 며칠 지난 공고를 정리할지 (기본 90)")
    parser.add_argument("--apply", action="store_true", help="실제로 지운다 (없으면 미리 보기)")
    args = parser.parse_args()
    print(json.dumps(prune_index(args.days, args.apply), ensure_ascii=False, indent=2))
