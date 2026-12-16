"""Resolve the local Pi (magpie) model endpoint for live evaluation.

Pi keeps its provider credentials in an agent config, not in the repository.
When ``bench_live.py`` runs against the shared local model it reads that config
and exports the ``{PRESET}_KEY / {PRESET}_URL / {PRESET}_MODEL`` variables that
``app.services.llm_service`` already understands, so no second LLM client or
repo ``.env`` entry is needed. The repo ``.env`` is kept out of the process and
the preset proxy is blanked, so the run cannot fall back to a historical
provider, proxy or credential. The credential value is never logged or returned
- only the provider, endpoint and model id are reported.
"""

from __future__ import annotations

from ipaddress import ip_address
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

PROVIDER = "magpie"
DEFAULT_MODEL = "trae/DeepSeek-V4.1-Flash-max"
DOTENV_DISABLED_ENV = "PYTHON_DOTENV_DISABLED"


def disable_repo_dotenv() -> None:
    """Stop python-dotenv from loading the repo .env (historical provider/proxy).

    python-dotenv reads this variable when ``load_dotenv`` is called, so it must
    be set before ``app.services.llm_service`` (which calls it at import time).
    """
    os.environ[DOTENV_DISABLED_ENV] = "1"


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


def _validate_loopback_v1(base_url: str) -> str:
    """Reject anything but a loopback OpenAI base path of exactly ``/v1``."""
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Model endpoint must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Model endpoint must not embed userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("Model endpoint must not carry a query or fragment")
    if not _is_loopback(parsed.hostname):
        raise ValueError("Model endpoint must be loopback")
    if parsed.path.rstrip("/") != "/v1":
        raise ValueError("Model endpoint path must be /v1")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Model endpoint has an invalid port") from None
    if port == 0:
        raise ValueError("Model endpoint has an invalid port")
    return f"{parsed.scheme}://{parsed.netloc}/v1"


def _config_dir() -> Path:
    override = os.getenv("PI_AGENT_DIR")
    return Path(override).expanduser() if override else Path.home() / ".pi" / "agent"


def _models_path() -> Path:
    override = os.getenv("PI_MODELS_JSON")
    return Path(override).expanduser() if override else _config_dir() / "models.json"


def resolve(provider: str = PROVIDER, model: str | None = None) -> dict:
    """Return the endpoint, credential and model id Pi is configured to serve."""
    config_path = _models_path()
    if not config_path.is_file():
        raise FileNotFoundError(f"Pi agent config not found: {config_path}")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    entry = (config.get("providers") or {}).get(provider)
    if not entry:
        raise KeyError(f"Provider '{provider}' is not configured in {config_path}")
    base_url = (entry.get("baseUrl") or "").strip()
    api_key = (entry.get("apiKey") or "").strip()
    if not base_url or not api_key:
        raise ValueError(f"Provider '{provider}' is missing baseUrl/apiKey in {config_path}")
    wanted = (model or os.getenv("PI_MODEL") or DEFAULT_MODEL).strip()
    offered = [item.get("id") for item in entry.get("models") or []]
    if offered and wanted not in offered:
        raise ValueError(f"Model '{wanted}' is not offered by provider '{provider}'")
    return {"provider": provider, "base_url": _validate_loopback_v1(base_url),
            "api_key": api_key, "model": wanted}


def configure(provider: str = PROVIDER, model: str | None = None) -> dict:
    """Export the resolved endpoint for LLMService; return a secret-free summary."""
    disable_repo_dotenv()
    resolved = resolve(provider=provider, model=model)
    preset = resolved["provider"].upper()
    os.environ["LLM_PRESET"] = preset
    os.environ[f"{preset}_KEY"] = resolved["api_key"]
    os.environ[f"{preset}_URL"] = resolved["base_url"]
    os.environ[f"{preset}_MODEL"] = resolved["model"]
    os.environ[f"{preset}_PROXY"] = ""
    host = urlsplit(resolved["base_url"]).hostname
    excluded = os.getenv("no_proxy", os.getenv("NO_PROXY", ""))
    bypass = ",".join(filter(None, (excluded, host)))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = bypass
    return {key: resolved[key] for key in ("provider", "base_url", "model")}
