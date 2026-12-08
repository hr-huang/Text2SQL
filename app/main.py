from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes.text2sql import error_response, router
from app.core.errors import ServiceError
from app.runtime.queue import RedisQueue, redis_mode
from app.services.runtime_store import RuntimeStore
from app.workflow.graph import set_graph
from app.workflow.task_runner import open_runner, runtime_path

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
app_name = os.getenv("APP_NAME", "Enterprise Text2SQL")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if redis_mode():
        queue = RedisQueue.from_env()
        try:
            app.state.store = RuntimeStore(runtime_path() / "runtime.db")
            app.state.queue = queue
            yield
        finally:
            queue.close()
        return

    with open_runner() as runner, ThreadPoolExecutor(max_workers=4, thread_name_prefix="text2sql") as executor:
        app.state.runner = runner
        app.state.store = runner.store
        app.state.executor = executor
        app.state.queue = None
        set_graph(runner.graph)
        try:
            yield
        finally:
            set_graph(None)


app = FastAPI(title=app_name, lifespan=lifespan)
app.include_router(router, prefix="/api")
app.mount("/static", StaticFiles(directory=ROOT / "frontend"), name="static")


@app.exception_handler(ServiceError)
async def handle_service_error(request: Request, exc: ServiceError):
    return error_response(exc)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    return error_response(ServiceError("INVALID_ARGUMENT", "请求参数无效。"))


@app.get("/health")
def health_check():
    return {"status": "ok", "app": app_name, "env": os.getenv("APP_ENV", "dev")}


@app.get("/demo")
def demo_page():
    return FileResponse(ROOT / "frontend" / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")))
