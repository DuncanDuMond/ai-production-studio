"""Local Ollama inference client.

This module talks only to a user-configured Ollama HTTP endpoint. It never
falls back to another provider and never reads keys from the environment.
Responses are treated as data: the caller still runs schema and citation
checks before anything is returned as output.
"""

from __future__ import annotations

import json
import os
import time
from urllib.parse import urlsplit

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DISCOVERY_TIMEOUT = 10.0
# First load of a local model can take minutes; generation is bounded separately.
GENERATE_TIMEOUT = 600.0


class OllamaError(Exception):
    """A local inference request failed or its response was unusable."""


def base_url() -> str:
    return os.getenv("STUDIO_OLLAMA_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL


def model_name() -> str:
    return os.getenv("STUDIO_OLLAMA_MODEL", "").strip()


def _valid_base_url(value: str) -> bool:
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (
        url.scheme in {"http", "https"}
        and bool(url.hostname)
        and not url.username
        and not url.password
        and not url.query
        and not url.fragment
    )


def _client(timeout: float = DISCOVERY_TIMEOUT) -> httpx.Client:
    # No proxy, no redirects, no ambient environment: the endpoint is explicit.
    return httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False)


def _post(path: str, payload: dict) -> dict:
    if not _valid_base_url(base_url()):
        raise OllamaError("Ollama base URL must be an HTTP(S) URL without userinfo, query or fragment.")
    try:
        with _client(GENERATE_TIMEOUT) as client:
            response = client.post(f"{base_url().rstrip('/')}{path}", json=payload)
    except httpx.HTTPError as exc:
        raise OllamaError(f"Could not reach Ollama at the configured base URL ({type(exc).__name__}).") from exc
    if response.status_code != 200:
        raise OllamaError(f"Ollama returned HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError as exc:
        raise OllamaError("Ollama returned a non-JSON response.") from exc
    if not isinstance(data, dict):
        raise OllamaError("Ollama returned a non-object JSON response.")
    return data


def list_models() -> dict:
    """Return installed models and any currently running model with VRAM size."""
    try:
        with _client(DISCOVERY_TIMEOUT) as client:
            response = client.get(f"{base_url().rstrip('/')}/api/tags")
    except httpx.HTTPError as exc:
        raise OllamaError(f"Could not reach Ollama at the configured base URL ({type(exc).__name__}).") from exc
    if response.status_code != 200:
        raise OllamaError(f"Ollama returned HTTP {response.status_code} while listing models.")
    try:
        data = response.json()
    except ValueError as exc:
        raise OllamaError("Ollama returned a non-JSON model list.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise OllamaError("Ollama model list was malformed.")

    models = []
    for entry in data["models"]:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("model")
        if not isinstance(name, str) or not name.strip():
            continue
        details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
        models.append({
            "name": name,
            "size_bytes": entry.get("size"),
            "context_length": details.get("context_length"),
            "capabilities": [c for c in entry.get("capabilities", []) if isinstance(c, str)],
        })
    models.sort(key=lambda item: item["name"])

    running = []
    try:
        with _client(DISCOVERY_TIMEOUT) as client:
            response = client.get(f"{base_url().rstrip('/')}/api/ps")
        if response.status_code == 200:
            data = response.json()
            for entry in data.get("models", []) if isinstance(data, dict) else []:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name") or entry.get("model")
                if not isinstance(name, str) or not name.strip():
                    continue
                running.append({
                    "name": name,
                    "size_vram_bytes": entry.get("size_vram"),
                    "memory_bytes": entry.get("memory"),
                })
    except (OllamaError, httpx.HTTPError, ValueError):
        # /api/ps is diagnostic; its absence must not hide the model list.
        pass
    return {"models": models, "running": running}


def generate(prompt: str, retrieved: list[dict], schema: dict, instructions: str,
             model: str) -> tuple[dict, dict]:
    """Send one structured chat request and return (payload, usage)."""
    if not model:
        raise OllamaError("Set STUDIO_OLLAMA_MODEL to an installed Ollama model name.")
    user_input = json.dumps({"query": prompt, "documents": retrieved}, ensure_ascii=False)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_input},
        ],
        "format": schema,
        "stream": False,
        "options": {"temperature": 0},
    }
    started = time.perf_counter()
    data = _post("/api/chat", payload)
    latency_ms = (time.perf_counter() - started) * 1000
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise OllamaError("Ollama response omitted message.content.")
    try:
        parsed = json.loads(content)
    except ValueError as exc:
        raise OllamaError("Ollama returned text that was not JSON; structured output was not enforced.") from exc
    if not isinstance(parsed, dict):
        raise OllamaError("Ollama structured output was not a JSON object.")
    usage = {
        "prompt_tokens": data.get("prompt_eval_count"),
        "completion_tokens": data.get("eval_count"),
        "latency_ms": round(latency_ms, 2),
        "total_duration_ms": None,
    }
    total = data.get("total_duration")
    if isinstance(total, (int, float)):
        usage["total_duration_ms"] = round(total / 1_000_000, 2)
    return parsed, usage