import json
import os
import sys
from types import SimpleNamespace

import pytest
from dotenv import load_dotenv

from scripts import bench_live
from scripts.pi_magpie import configure, disable_repo_dotenv, resolve

MODEL = "trae/DeepSeek-V4.1-Flash-max"


def _write(tmp_path, base_url="http://127.0.0.1:3425/v1"):
    payload = {"providers": {"magpie": {
        "api": "openai-completions", "apiKey": "magpie", "baseUrl": base_url,
        "models": [{"id": MODEL}],
    }}}
    path = tmp_path / "models.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_resolve_reads_pi_provider_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_MODELS_JSON", str(_write(tmp_path)))
    resolved = resolve()
    assert resolved["base_url"] == "http://127.0.0.1:3425/v1"
    assert resolved["model"] == MODEL
    assert resolved["api_key"] == "magpie"


def test_configure_exports_preset_and_disables_dotenv_and_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setenv("PI_MODELS_JSON", str(_write(tmp_path)))
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.setenv("MAGPIE_PROXY", "http://127.0.0.1:7897")
    summary = configure()
    assert os.environ["LLM_PRESET"] == "MAGPIE"
    assert os.environ["MAGPIE_URL"] == "http://127.0.0.1:3425/v1"
    assert os.environ["MAGPIE_MODEL"] == MODEL
    assert os.environ["MAGPIE_PROXY"] == ""
    assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"
    assert set(summary) == {"provider", "base_url", "model"}


@pytest.mark.parametrize("base_url", [
    "https://api.deepseek.com/v1",
    "http://127.0.0.1:3425",
    "http://127.0.0.1:3425/v2",
    "http://user:secret@127.0.0.1:3425/v1",
    "http://127.0.0.1:3425/v1?x=1",
    "http://127.0.0.1:3425/v1#frag",
])
def test_non_loopback_or_non_v1_endpoints_are_rejected(tmp_path, monkeypatch, base_url):
    monkeypatch.setenv("PI_MODELS_JSON", str(_write(tmp_path, base_url=base_url)))
    with pytest.raises(ValueError):
        resolve()


def test_unknown_model_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_MODELS_JSON", str(_write(tmp_path)))
    with pytest.raises(ValueError):
        resolve(model="not/configured")


def test_disabled_dotenv_does_not_load_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env_file = tmp_path / ".env"
    env_file.write_text("HISTORICAL_KEY=should-not-appear\n", encoding="utf-8")
    monkeypatch.delenv("HISTORICAL_KEY", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    disable_repo_dotenv()
    assert load_dotenv(env_file) is False
    assert "HISTORICAL_KEY" not in os.environ


def test_live_resume_retries_unavailable_cases_and_keeps_scored_results(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", [
        "bench_live.py", "--variants", "simple_optimized", "--jobs", "1", "--ids", "1", "2",
        "--output", str(output), "--scratch", str(tmp_path / "cache"),
    ])
    monkeypatch.setattr(bench_live, "compile_graph", lambda: None)
    monkeypatch.setattr(bench_live, "LLMService", lambda: SimpleNamespace(model=MODEL))
    calls = []

    def score(items, graph, **kwargs):
        item = items[0]
        key = item["id"]
        code = "MODEL_UNAVAILABLE" if key == 2 and key not in calls else None
        calls.append(key)
        return {"results": [{
            "id": key, "difficulty": item["difficulty"], "match": False, "answer_match": False,
            "status": "exec_error" if code else "mismatch", "error": code, "elapsed": 0,
            "task_usage": {}, "schema_coverage": {},
        }]}

    monkeypatch.setattr(bench_live, "run_eval_set", score)
    with pytest.raises(SystemExit) as first:
        bench_live.main()
    assert first.value.code == 2
    assert json.loads(output.read_text(encoding="utf-8"))["temporarily_unavailable_cases"] == 1

    bench_live.main()

    result = json.loads(output.read_text(encoding="utf-8"))
    assert calls == [1, 2, 2]
    assert [row["status"] for row in result["results"]] == ["mismatch", "mismatch"]
    assert result["temporarily_unavailable_cases"] == 0
