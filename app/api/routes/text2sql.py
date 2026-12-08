import asyncio
import json
import re
from secrets import token_urlsafe
from time import monotonic
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.errors import ServiceError
from app.schemas.request import Text2SQLRequest
from app.schemas.response import Text2SQLResponse
from app.services.datasources import load_catalog
from app.services.db_service import DBService

router = APIRouter()
COOKIE = "text2sql_owner"
OWNER_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
TERMINAL = {"SUCCEEDED", "FAILED", "INTERRUPTED"}
HTTP_CODES = {
    "FORBIDDEN_DATASOURCE": 403,
    "FORBIDDEN_SQL": 403,
    "TASK_NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    "SESSION_BUSY": 409,
    "IDEMPOTENCY_CONFLICT": 409,
    "SESSION_DATASOURCE_MISMATCH": 409,
    "INTERRUPTED": 409,
    "INVALID_SQL": 422,
    "INVALID_ARGUMENT": 422,
    "DEPENDENCY_FAILED": 422,
    "MODEL_NOT_CONFIGURED": 503,
    "MODEL_UNAVAILABLE": 503,
    "DATASOURCE_UNAVAILABLE": 503,
    "TOOL_UNAVAILABLE": 503,
    "TOOL_TIMEOUT": 504,
    "BUDGET_EXCEEDED": 504,
}


def error_response(exc: ServiceError, trace_id: str | None = None) -> JSONResponse:
    details = {"code": exc.code, "message": str(exc), "trace_id": trace_id or str(uuid4())}
    if hasattr(exc, "task_id"):
        details["task_id"] = exc.task_id
    return JSONResponse({"error": details}, status_code=HTTP_CODES.get(exc.code, 500))


def _owner(request: Request) -> tuple[str, bool]:
    token = request.cookies.get(COOKIE, "")
    if OWNER_FORMAT.fullmatch(token):
        return token, False
    return token_urlsafe(32), True


def _set_owner(response: Response, request: Request, token: str, is_new: bool) -> None:
    if is_new:
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")


def _session_id(raw: str | None) -> str | None:
    if raw:
        try:
            return str(UUID(raw))
        except ValueError:
            # V1 accepted arbitrary session labels without storing them.
            pass
    return None


def _start(request: Request, req: Text2SQLRequest, token: str):
    runner = request.app.state.runner
    task, created = runner.start(
        token, req.datasource_id, req.question, _session_id(req.session_id), req.idempotency_key,
    )
    future = request.app.state.executor.submit(runner.run, task) if created else None
    return task, future


def _public_task(task: dict) -> dict:
    result = {
        key: task[key] for key in
        ("task_id", "trace_id", "session_id", "status", "attempt", "recoverable", "result")
    }
    if task["error_code"]:
        result["error"] = {"code": task["error_code"], "message": task["error_message"],
                           "trace_id": task["trace_id"]}
    else:
        result["error"] = None
    return result


@router.get("/schema")
def get_schema(datasource_id: str = "ecommerce_db"):
    catalog = load_catalog(datasource_id)
    db = DBService()
    tables = []
    for table in catalog.data["tables"]:
        name = table["table_name"]
        safe_name = '"' + name.replace('"', '""') + '"'
        row = db.execute_readonly_sql(datasource_id, f"SELECT COUNT(*) AS n FROM {safe_name}")
        tables.append({
            "table_name": name, "business_name": table.get("business_name", name),
            "primary_key": table.get("primary_key"),
            "row_count": row["rows"][0]["n"] if row["success"] else None,
            "columns": [
                {"column_name": col["column_name"], "type": col.get("type", ""),
                 "is_primary_key": col.get("is_primary_key", False),
                 "sample_values": col.get("sample_values", [])[:3]}
                for col in table["columns"]
            ],
        })
    return {"datasource_id": datasource_id, "schema_version": catalog.version, "tables": tables}


@router.post("/text2sql", response_model=Text2SQLResponse)
async def text2sql(req: Text2SQLRequest, request: Request, response: Response):
    token, is_new = _owner(request)
    task, future = await asyncio.to_thread(_start, request, req, token)
    if future:
        task = await asyncio.shield(asyncio.wrap_future(future))
    if task["status"] in {"FAILED", "INTERRUPTED"}:
        response = error_response(ServiceError(task["error_code"], task["error_message"]), task["trace_id"])
    elif task["status"] == "RUNNING":
        response = JSONResponse(_public_task(task), status_code=202)
    else:
        _set_owner(response, request, token, is_new)
        return {**task["result"], "task_id": task["task_id"], "session_id": task["session_id"],
                "status": task["status"]}
    _set_owner(response, request, token, is_new)
    return response


def _sse(payload: dict, event_id: int | None = None) -> str:
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return prefix + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _stream(request: Request, task: dict, after: int, *, legacy: bool):
    store = request.app.state.runner.store
    task_id = task["task_id"]
    heartbeat = monotonic()
    if legacy:
        yield _sse({"type": "start", "task_id": task_id, "session_id": task["session_id"],
                    "trace_id": task["trace_id"], "question": task["question"]})
    while not await request.is_disconnected():
        events = await asyncio.to_thread(store.events, task_id, after)
        for event in events:
            after = event["event_id"]
            if not legacy:
                yield _sse(event, after)
            elif event["type"] == "node_finished":
                payload = event["payload"]
                yield _sse({"type": "node", "node": payload["node"], **payload.get("output", {})}, after)
            elif event["type"] == "tool_finished":
                yield _sse({"type": "tool", **event["payload"]}, after)
        if len(events) == 200:
            continue
        task = await asyncio.to_thread(store.get_task, task_id)
        if task["status"] in TERMINAL:
            # A terminal record may have committed after the first event read.
            if await asyncio.to_thread(store.events, task_id, after, 1):
                continue
            if legacy and task["status"] == "SUCCEEDED":
                result = task["result"]
                yield _sse({"type": "cost_summary", "tokens": result["usage"]["total_tokens"],
                            "calls": result["usage"]["calls"]})
                yield _sse({"type": "done", **_public_task(task)})
            elif legacy:
                yield _sse({"type": "error", **_public_task(task)})
            return
        if monotonic() - heartbeat >= 10:
            yield ": ping\n\n"
            heartbeat = monotonic()
        await asyncio.sleep(0.15)


def _stream_response(request: Request, task: dict, after: int = 0, *, legacy: bool = False):
    return StreamingResponse(_stream(request, task, after, legacy=legacy), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/text2sql/stream")
async def text2sql_stream(req: Text2SQLRequest, request: Request):
    token, is_new = _owner(request)
    task, _ = await asyncio.to_thread(_start, request, req, token)
    response = _stream_response(request, task, legacy=True)
    _set_owner(response, request, token, is_new)
    return response


@router.get("/tasks/{task_id}")
def get_task(task_id: str, request: Request):
    token, _ = _owner(request)
    return _public_task(request.app.state.runner.store.get_task(task_id, token))


@router.get("/tasks/{task_id}/events")
def task_events(task_id: str, request: Request, after: int = Query(0, ge=0, le=2**63 - 1)):
    raw_id = request.headers.get("last-event-id")
    if raw_id is not None:
        if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 19 or int(raw_id) > 2**63 - 1:
            raise ServiceError("INVALID_ARGUMENT", "Last-Event-ID 必须是非负整数。")
        after = max(after, int(raw_id))
    token, _ = _owner(request)
    task = request.app.state.runner.store.get_task(task_id, token)
    return _stream_response(request, task, after)


@router.post("/tasks/{task_id}/resume")
def resume_task(task_id: str, request: Request):
    token, _ = _owner(request)
    runner = request.app.state.runner
    task, claimed = runner.store.resume(task_id, token)
    if claimed:
        request.app.state.executor.submit(runner.run, task)
    return JSONResponse(_public_task(task), status_code=202 if task["status"] == "RUNNING" else 200)
