"""Client for Ollama's HTTP API.

The planner talks to Ollama on this computer. The coding model can be on another
computer, behind ModelTurnstile, which accepts the same requests plus a token.
"""

import logging
import socket
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import CHARACTERS_PER_TOKEN, Settings
from app.formatting import format_bytes

logger = logging.getLogger(__name__)

# A computer can disappear in the middle of an answer, for example because it goes to sleep.
# These notice it after about a minute. Otherwise DraftGate would wait until the time is up.
_KEEP_ALIVE = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)] + [
    (socket.IPPROTO_TCP, getattr(socket, name), value)
    for name, value in (
        ("TCP_KEEPIDLE", 30),
        ("TCP_KEEPALIVE", 30),  # what macOS calls it
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
    )
    if hasattr(socket, name)
]

# What ModelTurnstile says no to.
_REFUSALS = {
    401: "The model server didn't accept the token.",
    403: "The model server doesn't allow this computer or this model.",
    429: "The model server is busy with another request.",
}


class OllamaError(RuntimeError):
    """A model request failed. The message is safe to show to people."""


class OllamaUnavailableError(OllamaError):
    """The model server could not be reached."""


class OllamaResponseError(OllamaError):
    """The model server answered with an error or something unexpected."""


class ModelFailedError(OllamaResponseError):
    """Ollama is running, but something went wrong with the model behind it."""


class PromptTooLongError(OllamaError):
    """The prompt and its reply don't fit in the largest allowed context window."""


@dataclass(frozen=True)
class ModelServer:
    base_url: str
    token: str


@dataclass(frozen=True)
class OllamaModel:
    name: str
    size: int | None = None
    parameter_size: str | None = None
    quantization_level: str | None = None

    @property
    def detail_label(self) -> str:
        size_label = format_bytes(self.size) if self.size is not None else None
        details = (self.parameter_size, self.quantization_level, size_label)
        return " · ".join(value for value in details if value)


@dataclass(frozen=True)
class OllamaGeneration:
    model: str
    response: str
    prompt_tokens: int | None = None
    response_tokens: int | None = None
    total_duration_nanoseconds: int | None = None
    was_cut_off: bool = False

    @property
    def duration_label(self) -> str | None:
        if self.total_duration_nanoseconds is None:
            return None
        return f"{self.total_duration_nanoseconds / 1_000_000_000:.1f} seconds"


def list_models(settings: Settings) -> list[OllamaModel]:
    """The models installed in the local Ollama server."""
    return _list_models(settings, _planner_server(settings))


def list_coder_models(settings: Settings) -> list[OllamaModel]:
    """The models the coding server offers."""
    return _list_models(settings, _coder_server(settings))


def generate_response(
    settings: Settings,
    *,
    model: str,
    prompt: str,
    schema: dict[str, Any] | None = None,
) -> OllamaGeneration:
    """Send a prompt to a model on the local Ollama server."""
    return _generate(settings, _planner_server(settings), model=model, prompt=prompt, schema=schema)


def generate_coder_response(
    settings: Settings,
    *,
    prompt: str,
    schema: dict[str, Any],
) -> OllamaGeneration:
    """Send a prompt to the coding model and hold its reply to a JSON schema."""
    return _generate(
        settings,
        _coder_server(settings),
        model=settings.coder_model,
        prompt=prompt,
        schema=schema,
    )


def context_window(prompt: str, *, reply_tokens: int, limit: int) -> int:
    """Pick a context size that holds the prompt and the reply.

    Left alone, Ollama uses about 4,000 tokens on most graphics cards and throws
    away the rest of a longer prompt without saying so. Sizes go up by doubling,
    because Ollama reloads the model every time the size changes.
    """
    needed = _guess_tokens(prompt) + reply_tokens
    if needed > limit:
        raise PromptTooLongError(
            f"This request needs a context window of about {needed:,} tokens, and the limit is "
            f"{limit:,}. Shorten the request or raise DRAFTGATE_CONTEXT_TOKENS."
        )
    size = 8_192
    while size < needed:
        size *= 2
    return min(size, limit)


def _guess_tokens(text: str) -> int:
    return int(len(text) / CHARACTERS_PER_TOKEN)


def _planner_server(settings: Settings) -> ModelServer:
    return ModelServer(base_url=settings.ollama_base_url, token="")


def _coder_server(settings: Settings) -> ModelServer:
    return ModelServer(base_url=settings.coder_base_url, token=settings.coder_token)


def _list_models(settings: Settings, server: ModelServer) -> list[OllamaModel]:
    timeout = httpx.Timeout(10.0, connect=settings.ollama_connect_timeout_seconds)
    payload = _request_json(server, "GET", "/api/tags", timeout=timeout)
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        raise OllamaResponseError("The model server did not return a model list.")

    models = []
    for raw_model in raw_models:
        if not isinstance(raw_model, dict):
            continue
        name = raw_model.get("name") or raw_model.get("model")
        if not isinstance(name, str) or not name.strip():
            continue
        details = raw_model.get("details")
        if not isinstance(details, dict):
            details = {}
        models.append(
            OllamaModel(
                name=name.strip(),
                size=_typed(raw_model.get("size"), int),
                parameter_size=_typed(details.get("parameter_size"), str),
                quantization_level=_typed(details.get("quantization_level"), str),
            )
        )
    return sorted(models, key=lambda model: model.name.casefold())


def _generate(
    settings: Settings,
    server: ModelServer,
    *,
    model: str,
    prompt: str,
    schema: dict[str, Any] | None = None,
) -> OllamaGeneration:
    window = context_window(
        prompt,
        reply_tokens=settings.ollama_min_reply_tokens,
        limit=settings.ollama_context_tokens,
    )
    body: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {
            "num_ctx": window,
            "num_predict": min(window - _guess_tokens(prompt), settings.ollama_max_reply_tokens),
        },
    }
    if schema is not None:
        body["format"] = schema
    timeout = httpx.Timeout(
        settings.ollama_generation_timeout_seconds,
        connect=settings.ollama_connect_timeout_seconds,
    )
    try:
        payload = _request_json(server, "POST", "/api/generate", timeout=timeout, body=body)
    except ModelFailedError:
        # Ollama sometimes loses the connection to its own model process, mostly with long
        # prompts. The next request gets a new connection and works.
        payload = _request_json(server, "POST", "/api/generate", timeout=timeout, body=body)
    response_text = payload.get("response")
    if not isinstance(response_text, str):
        raise OllamaResponseError("The model server did not return any text.")

    return OllamaGeneration(
        model=_typed(payload.get("model"), str) or model,
        response=response_text,
        prompt_tokens=_typed(payload.get("prompt_eval_count"), int),
        response_tokens=_typed(payload.get("eval_count"), int),
        total_duration_nanoseconds=_typed(payload.get("total_duration"), int),
        was_cut_off=payload.get("done_reason") == "length",
    )


def _request_json(
    server: ModelServer,
    method: str,
    path: str,
    *,
    timeout: httpx.Timeout,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {server.token}"} if server.token else {}
    try:
        transport = httpx.HTTPTransport(socket_options=_KEEP_ALIVE)
        with httpx.Client(transport=transport, timeout=timeout, headers=headers) as client:
            response = client.request(method, f"{server.base_url}{path}", json=body)
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        # Useful to whoever runs the server, but not something to show on a page.
        logger.warning("HTTP %s from %s: %s", status, server.base_url, error.response.text[:500])
        error_type = ModelFailedError if status == 500 else OllamaResponseError
        raise error_type(
            _REFUSALS.get(status, f"The model server answered with HTTP {status}.")
        ) from error
    except httpx.ReadTimeout as error:
        raise OllamaResponseError("The model server took too long.") from error
    except (httpx.RequestError, httpx.InvalidURL) as error:
        raise OllamaUnavailableError("The model server could not be reached.") from error
    except ValueError as error:
        raise OllamaResponseError("The model server's answer was not JSON.") from error

    if not isinstance(payload, dict) or "error" in payload:
        raise OllamaResponseError("The model server returned an error.")
    return payload


def _typed(value: Any, expected: type) -> Any:
    """The value if it has the right type, otherwise None."""
    return value if isinstance(value, expected) and not isinstance(value, bool) else None
