from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import subprocess
import sys

from app.core.errors import ServiceError
from app.services.llm_service import PROVIDER_BLOCKS


class V1Graph:
    def __init__(self, process: subprocess.Popen):
        self.process = process

    def invoke(self, state: dict) -> dict:
        payload = {"question": state["question"], "force_decompose": state.get("force_decompose", False)}
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise ServiceError("LEGACY_EXIT", "V1 评测子进程退出。")
        reply = json.loads(line)
        if reply.get("error"):
            status = reply.get("status") or 0
            if status in PROVIDER_BLOCKS:
                raise ServiceError(*PROVIDER_BLOCKS[status])
            if reply["error"] in {"APIConnectionError", "APITimeoutError"} or status in {408, 429} or status >= 500:
                raise ServiceError("MODEL_UNAVAILABLE", "V1 模型服务暂不可用。")
            raise ServiceError("LEGACY_GRAPH_ERROR", "V1 Graph 执行失败。")
        return reply["result"]


@contextmanager
def open_v1(repo: Path, python: Path | None, cache_dir: Path, *, warm: bool = False):
    cache_dir.mkdir(parents=True, exist_ok=True)
    worker = Path(__file__).resolve().with_name("v1_eval_worker.py")
    with subprocess.Popen(
        [str(python or sys.executable), str(worker), str(repo.resolve()), "warm" if warm else "cold"],
        cwd=cache_dir, env={**os.environ, "PYTHONUTF8": "1"}, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True, encoding="utf-8",
    ) as process:
        try:
            if process.stdout.readline().strip() != '{"ready": true}':
                raise ServiceError("LEGACY_EXIT", "V1 评测进程启动失败。")
            yield V1Graph(process)
        finally:
            with suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
