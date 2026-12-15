from datetime import date

from fastapi import FastAPI, HTTPException

app = FastAPI(title="Проверка оценок")


@app.get("/health")
def health():
    return {"status": "ok"}


# Проверяем предмет, балл и дату до записи оценки.
@app.post("/validate")
def validate_grade(data: dict):
    subject = data.get("subject")
    score = data.get("score")
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(400, detail={"error": "Укажите предмет", "field": "subject"})
    if type(score) is not int or not 2 <= score <= 5:
        raise HTTPException(400, detail={"error": "Оценка должна быть целым числом от 2 до 5", "field": "score"})
    try:
        day = date.fromisoformat(data.get("date")).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(400, detail={"error": "Укажите дату в формате ГГГГ-ММ-ДД", "field": "date"})
    return {"subject": subject.strip(), "score": score, "date": day}
