import asyncio
import json
import os
from contextlib import asynccontextmanager, closing
from pathlib import Path
from time import perf_counter

import httpx
from alembic import command
from alembic.config import Config
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import create_admin, current_user, router
from app.db import connect, get_db
from app.diary_redis import new_cache_key, publish_grade, redis_call, redis_connection
from app.grade_service import validate_grade


def migrate():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")


# Применение миграций при запуске сервера
@asynccontextmanager
async def lifespan(app):
    migrate()
    with closing(connect()) as db:
        create_admin(db)
    app.state.stats_key = new_cache_key()
    async with redis_connection() as redis:
        app.state.redis = redis
        yield


app = FastAPI(title="Электронный дневник", lifespan=lifespan)
app.include_router(router)
static_dir = Path(__file__).with_name("static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")
listeners = set()


# Страница дневника работает на том же адресе, что и API.
@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(static_dir / "index.html", headers={
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    })


def announce_change(action, data):
    event = "data: " + json.dumps({"action": action, **data}, ensure_ascii=False) + "\n\n"
    for queue in listeners:
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(event)


# Открытые вкладки получают уведомление после каждой записи в базу.
@app.get("/api/events", tags=["Сервер"], summary="Поток изменений дневника")
async def events():
    async def stream():
        queue = asyncio.Queue(maxsize=1)
        listeners.add(queue)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    event = ": keep-alive\n\n"
                yield event
        finally:
            listeners.discard(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Ответ 400 при неверных данных
def bad_request(message, field):
    raise HTTPException(400, detail={"error": message, "field": field})


# Проверка номера и буквы класса
def check_class(value):
    if not isinstance(value, str):
        bad_request("Класс должен быть строкой", "school_class")

    value = value.strip()
    if len(value) < 2 or value[:-1] not in [str(n) for n in range(1, 12)]:
        bad_request("Укажите класс от 1 до 11 с буквой, например 8А", "school_class")
    if value[-1] not in "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯABCDEFGHIJKLMNOPQRSTUVWXYZ":
        bad_request("После номера класса нужна заглавная буква", "school_class")
    return value


# Проверка данных ученика
def check_student(data, creating=False):
    result = data.copy()
    for field in result:
        if field not in ["full_name", "school_class", "status"]:
            bad_request("Неизвестное поле", field)

    if creating:
        for field in ["full_name", "school_class"]:
            if field not in result:
                bad_request("Обязательное поле", field)
        if "status" not in result:
            result["status"] = "active"

    if "full_name" in result:
        name = result["full_name"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 150:
            bad_request("ФИО должно быть строкой от 1 до 150 символов", "full_name")
        result["full_name"] = name.strip()

    if "school_class" in result:
        result["school_class"] = check_class(result["school_class"])

    if "status" in result and result["status"] not in ["active", "inactive"]:
        bad_request("Статус: active или inactive", "status")
    return result


# Единый формат ответов с ошибками
@app.exception_handler(StarletteHTTPException)
async def http_error(request, exc):
    if isinstance(exc.detail, dict):
        body = exc.detail
    else:
        body = {"error": str(exc.detail), "field": "request"}
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


# Ответ 400, если FastAPI не смог разобрать запрос
@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    error = exc.errors()[0]
    field = str(error["loc"][-1])
    if error["type"] == "json_invalid":
        field = "body"
    return JSONResponse(
        status_code=400,
        content={"error": error["msg"], "field": field},
    )


# Запись запроса и времени обработки в лог
@app.middleware("http")
async def log_request(request: Request, call_next):
    start = perf_counter()
    status = 500
    try:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        status = response.status_code
        return response
    finally:
        duration = (perf_counter() - start) * 1000
        print(f"{request.method} {request.url.path} {status} {duration:.2f}ms", flush=True)


# Поиск ученика по ID
def find_student(db, student_id):
    row = db.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "Ученик не найден", "field": "id"})
    return dict(row)


# Изменять ученика и его оценки может владелец или администратор.
async def owned_student(student_id: int, user=Depends(current_user), db=Depends(get_db)):
    student = find_student(db, student_id)
    if user["role"] != "admin" and student["owner_id"] != user["id"]:
        raise HTTPException(403, "Изменять запись может только владелец или администратор")
    return student


# Проверка работы сервера
@app.get("/health", tags=["Сервер"], summary="Проверить работу сервера",
         response_description="Сервер работает")
async def health():
    return {"status": "ok"}


# Добавление ученика
@app.post("/api/students", status_code=201, tags=["Ученики"], summary="Добавить ученика",
          response_description="Ученик добавлен")
async def create_student(
    data: dict = Body(examples=[{"full_name": "Иванов Иван", "school_class": "8А"}]),
    db=Depends(get_db),
    user=Depends(current_user),
):
    student = check_student({key: value for key, value in data.items() if key != "owner_id"},
                            creating=True)
    student["owner_id"] = user["id"]
    with db:
        cursor = db.execute(
            "INSERT INTO students (full_name, school_class, status, owner_id) VALUES (?, ?, ?, ?)",
            (student["full_name"], student["school_class"], student["status"], student["owner_id"]),
        )
    student["id"] = cursor.lastrowid
    announce_change("created", student)
    return student


# Список учеников с фильтром и поиском по ФИО
@app.get("/api/students", tags=["Ученики"], summary="Посмотреть список учеников",
         response_description="Список учеников")
async def list_students(
    limit: int = Query(10, description="Сколько учеников показать"),
    offset: int = Query(0, description="Сколько учеников пропустить"),
    school_class: str | None = Query(None, description="Фильтр по классу, например 8А"),
    q: str = Query("", description="Поиск по ФИО без учёта регистра"),
    db=Depends(get_db),
):
    if limit < 1 or limit > 100:
        bad_request("limit должен быть от 1 до 100", "limit")
    if offset < 0:
        bad_request("offset не может быть отрицательным", "offset")
    conditions = []
    params = []
    if school_class is not None:
        conditions.append("school_class = ?")
        params.append(check_class(school_class))
    if q.strip():
        conditions.append("instr(casefold(full_name), casefold(?)) > 0")
        params.append(q.strip())
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    rows = db.execute("SELECT * FROM students" + where + " ORDER BY id LIMIT ? OFFSET ?",
                      (*params, limit, offset))
    return [dict(row) for row in rows]


# Средний балл и количество оценок по каждому предмету
@app.get("/api/students/stats", tags=["Оценки"], summary="Посмотреть статистику по предметам",
         response_description="Средний балл и количество оценок по каждому предмету")
async def student_stats(response: Response, db=Depends(get_db)):
    redis = app.state.redis
    key = app.state.stats_key
    if redis is not None:
        cached = await redis_call(redis.get, key)
        if cached is not None and key == app.state.stats_key:
            response.headers["X-Cache"] = "HIT"
            return json.loads(cached)
        key = app.state.stats_key
    rows = db.execute(
        """SELECT subject, AVG(score) AS average_score, COUNT(*) AS grade_count
           FROM grades GROUP BY subject ORDER BY subject"""
    )
    stats = [dict(row) for row in rows]
    if redis is not None:
        await redis_call(redis.set, key, json.dumps(stats, ensure_ascii=False), ex=30)
    response.headers["X-Cache"] = "MISS"
    return stats


# Получение одного ученика
@app.get("/api/students/{student_id}", tags=["Ученики"], summary="Посмотреть ученика",
         response_description="Данные ученика")
async def get_student(student_id: int, db=Depends(get_db)):
    return find_student(db, student_id)


# Изменение переданных полей ученика
@app.patch("/api/students/{student_id}", tags=["Ученики"], summary="Изменить данные ученика",
           response_description="Обновлённые данные ученика")
async def update_student(
    student_id: int, data: dict = Body(examples=[{"school_class": "9А"}]),
    db=Depends(get_db), student=Depends(owned_student),
):
    student.update(check_student(data))
    with db:
        db.execute(
            "UPDATE students SET full_name = ?, school_class = ?, status = ? WHERE id = ?",
            (student["full_name"], student["school_class"], student["status"], student_id),
        )
    announce_change("updated", {"id": student_id})
    return student


# Удаление ученика и его оценок
@app.delete("/api/students/{student_id}", status_code=204, tags=["Ученики"],
            summary="Удалить ученика", response_description="Ученик и его оценки удалены")
async def delete_student(student_id: int, db=Depends(get_db), student=Depends(owned_student)):
    with db:
        db.execute("DELETE FROM students WHERE id = ?", (student_id,))
    app.state.stats_key = new_cache_key()
    announce_change("deleted", {"id": student_id})
    return Response(status_code=204)


# В Docker оценку проверяет соседний сервис; без Docker — та же функция локально.
async def check_grade(data):
    service_url = os.getenv("GRADE_SERVICE_URL")
    if not service_url:
        return validate_grade(data)

    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.post(f"{service_url}/validate", json=data)
        if response.status_code == 400:
            detail = response.json()["detail"]
            if isinstance(detail["error"], str) and isinstance(detail["field"], str):
                raise HTTPException(400, detail=detail)
        response.raise_for_status()
        grade = response.json()
        if not isinstance(grade, dict):
            raise ValueError("Ожидался JSON-объект")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, "Сервис проверки оценок недоступен") from exc
    try:
        return validate_grade(grade)
    except HTTPException as exc:
        raise HTTPException(503, "Сервис проверки оценок недоступен") from exc


# Добавление оценки ученику
@app.post("/api/students/{student_id}/grades", status_code=201, tags=["Оценки"],
          summary="Поставить оценку", response_description="Оценка добавлена",
          responses={409: {"description": "Оценка по этому предмету за эту дату уже есть"},
                     503: {"description": "Сервис проверки оценок недоступен"}})
async def create_grade(
    student_id: int,
    data: dict = Body(examples=[{"subject": "Математика", "score": 5, "date": "2026-11-07"}]),
    db=Depends(get_db),
    student=Depends(owned_student),
):
    grade = await check_grade(data)
    subject, score, day = grade["subject"], grade["score"], grade["date"]
    with db:
        cursor = db.execute(
            """INSERT INTO grades (student_id, subject, score, date)
               SELECT id, ?, ?, ? FROM students WHERE id = ?
               ON CONFLICT(student_id, subject, date) DO NOTHING""",
            (subject, score, day, student_id),
        )
        if cursor.rowcount == 0:
            find_student(db, student_id)
            raise HTTPException(409, detail={
                "error": "У ученика уже есть оценка по этому предмету за эту дату",
                "field": "date",
            })
    app.state.stats_key = new_cache_key()
    grade = {"id": cursor.lastrowid, "student_id": student_id, "subject": subject, "score": score, "date": day}
    announce_change("grade", {"id": student_id})
    if app.state.redis is not None:
        await publish_grade(app.state.redis, grade)
    return grade


# Список оценок ученика
@app.get("/api/students/{student_id}/grades", tags=["Оценки"],
         summary="Посмотреть оценки ученика", response_description="Список оценок ученика")
async def list_grades(student_id: int, db=Depends(get_db)):
    find_student(db, student_id)
    rows = db.execute("SELECT * FROM grades WHERE student_id = ? ORDER BY id", (student_id,))
    return [dict(row) for row in rows]
