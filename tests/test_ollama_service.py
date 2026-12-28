import dataclasses
import socket

import pytest

from app.config import Settings
from app.services import ollama_service
from app.services.ollama_service import (
    OllamaModel,
    OllamaResponseError,
    OllamaUnavailableError,
    PromptTooLongError,
    context_window,
)


def test_models_are_sorted_by_name(settings: Settings, model_server) -> None:
    model_server.models = ["zeta:latest", "Alpha:small"]

    models = ollama_service.list_models(settings)

    assert [model.name for model in models] == ["Alpha:small", "zeta:latest"]


def test_model_details_are_optional() -> None:
    full = OllamaModel("a", size=548_405_248, parameter_size="0.6B", quantization_level="Q4_K_M")

    assert full.detail_label == "0.6B · Q4_K_M · 523 MiB"
    assert OllamaModel("a").detail_label == ""


def test_requests_set_limits_and_a_context_size(settings: Settings, model_server) -> None:
    model_server.replies.append("Fine.")

    generation = ollama_service.generate_response(settings, model="planner:test", prompt="Hello")

    assert model_server.requests == [
        {
            "model": "planner:test",
            "prompt": "Hello",
            "stream": False,
            "options": {"num_ctx": 16_384, "num_predict": 16_382},
        }
    ]
    assert generation.response == "Fine."
    assert generation.prompt_tokens == 12
    assert not generation.was_cut_off


@pytest.mark.parametrize(
    ("characters", "expected"),
    [(100, 8_192), (10_240, 8_192), (10_243, 16_384), (120_000, 65_536)],
)
def test_the_context_window_always_fits_the_prompt(characters: int, expected: int) -> None:
    # Without this, Ollama reads about the last 4,000 tokens and ignores the rest.
    assert context_window("x" * characters, reply_tokens=4_096, limit=65_536) == expected


def test_a_reply_cannot_go_on_forever(settings: Settings, model_server) -> None:
    model_server.replies.append("Fine.")

    ollama_service.generate_response(settings, model="planner:test", prompt="x" * 30_000)

    # There's room for about 20,000 tokens. A model that repeats itself would use all of it.
    assert model_server.requests[0]["options"] == {"num_ctx": 32_768, "num_predict": 16_384}


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "didn't accept the token"),
        (403, "doesn't allow this computer or this model"),
        (429, "busy with another request"),
        (502, "answered with HTTP 502"),
    ],
)
def test_a_refusal_says_why(settings: Settings, model_server, status: int, message: str) -> None:
    connected = dataclasses.replace(settings, coder_base_url=model_server.url)
    model_server.replies.append(status)

    with pytest.raises(OllamaResponseError, match=message):
        ollama_service.generate_coder_response(connected, prompt="Hello", schema={})

    assert len(model_server.requests) == 1


def test_a_prompt_that_cannot_fit_is_refused() -> None:
    assert context_window("x" * 14_000, reply_tokens=4_096, limit=10_000) == 10_000
    with pytest.raises(PromptTooLongError, match="raise DRAFTGATE_CONTEXT_TOKENS"):
        context_window("x" * 30_000, reply_tokens=4_096, limit=10_000)


def test_a_smaller_context_window_shows_the_models_less_code(settings: Settings) -> None:
    small = dataclasses.replace(settings, ollama_context_tokens=32_768)

    assert 110_000 < settings.repository_context_characters <= 120_000
    assert 30_000 < small.repository_context_characters < 40_000


def test_the_longest_job_still_fits_in_the_window(settings: Settings) -> None:
    # The revised plan's prompt has the code, the first plan and the analysis in it.
    code = "x" * settings.repository_context_characters
    earlier_steps = "y" * 25_000

    window = context_window(
        code + earlier_steps + "z" * 2_000,
        reply_tokens=settings.ollama_min_reply_tokens,
        limit=settings.ollama_context_tokens,
    )

    assert window == settings.ollama_context_tokens


def test_the_coding_model_gets_a_token_and_a_schema(settings: Settings, model_server) -> None:
    connected = dataclasses.replace(
        settings, coder_base_url=model_server.url, coder_token="shared-token"
    )
    model_server.replies.append("{}")

    ollama_service.generate_coder_response(connected, prompt="Look", schema={"type": "object"})

    assert model_server.requests[0]["model"] == "coder:test"
    assert model_server.requests[0]["format"] == {"type": "object"}
    assert model_server.tokens == ["Bearer shared-token"]


def test_a_model_that_fails_is_asked_again_once(settings: Settings, model_server) -> None:
    model_server.replies += [500, "Fine."]
    assert (
        ollama_service.generate_response(settings, model="planner:test", prompt="Hello").response
        == "Fine."
    )

    model_server.replies += [500, 500, "Too late."]
    with pytest.raises(OllamaResponseError, match="HTTP 500"):
        ollama_service.generate_response(settings, model="planner:test", prompt="Hello")


def test_failures_have_messages_that_are_safe_to_show(
    settings: Settings, model_server, caplog
) -> None:
    offline = dataclasses.replace(settings, ollama_base_url="http://127.0.0.1:9")
    broken = dataclasses.replace(settings, ollama_base_url="not an address")

    for unreachable in (offline, broken):
        with pytest.raises(OllamaUnavailableError, match="could not be reached"):
            ollama_service.list_models(unreachable)
    model_server.replies.append(503)
    with pytest.raises(OllamaResponseError, match="HTTP 503"):
        ollama_service.generate_response(settings, model="planner:test", prompt="Hello")
    assert "something the user should not see" in caplog.text


def test_waiting_for_a_model_has_a_limit(settings: Settings) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        impatient = dataclasses.replace(
            settings,
            ollama_base_url=f"http://127.0.0.1:{silent.getsockname()[1]}",
            ollama_generation_timeout_seconds=0.1,
        )
        with pytest.raises(OllamaResponseError, match="took too long"):
            ollama_service.generate_response(impatient, model="planner:test", prompt="Hello")
