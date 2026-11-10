"""질문 분류 모델을 학습하고 backend/models/intent_clf.joblib 에 저장한다."""

from app.services.intent_classifier import train_and_save


if __name__ == "__main__":
    result = train_and_save()
    print(result)
