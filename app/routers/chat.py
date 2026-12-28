"""The "Ask a model" page: one prompt, one answer, nothing saved."""

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from app.config import Settings
from app.dependencies import get_settings, require_csrf
from app.services.ollama_service import OllamaError, OllamaModel, generate_response, list_models
from app.web import is_htmx, render

router = APIRouter(prefix="/chat")


def _load_models(settings: Settings) -> tuple[list[OllamaModel], str | None]:
    try:
        models = list_models(settings)
    except OllamaError:
        return [], "Ollama isn't answering. Check that it's running on this computer."
    if not models:
        return [], "Ollama is running, but no models are installed."
    return models, None


def _prompt_problem(
    settings: Settings, models: list[OllamaModel], model: str, prompt: str
) -> str | None:
    limit = settings.ollama_max_prompt_characters
    if not prompt:
        return "Enter a prompt first."
    if len(prompt) > limit:
        return f"The prompt is too long. The limit is {limit:,} characters."
    if model not in {installed.name for installed in models}:
        return "Choose a model that is currently installed in Ollama."
    return None


@router.get("")
def chat_page(request: Request) -> HTMLResponse:
    settings = get_settings(request)
    models, connection_error = _load_models(settings)
    return render(
        request,
        "chat.html",
        page_title="Ask a model",
        active_page="chat",
        models=models,
        connection_error=connection_error,
        maximum_prompt_characters=settings.ollama_max_prompt_characters,
    )


@router.post("/generate")
def generate(
    request: Request,
    model: str = Form(""),
    prompt: str = Form(""),
    csrf_token: str = Form(...),
) -> HTMLResponse:
    require_csrf(request, csrf_token)
    settings = get_settings(request)
    model, prompt = model.strip(), prompt.strip()
    models, connection_error = _load_models(settings)

    generation = None
    error = connection_error or _prompt_problem(settings, models, model, prompt)
    status_code = 503 if connection_error else 400
    if error is None:
        try:
            generation = generate_response(settings, model=model, prompt=prompt)
        except OllamaError:
            error = "Ollama couldn't answer. Check that this computer can run the model."
            status_code = 502

    exchange = {
        "selected_model": model,
        "submitted_prompt": prompt,
        "generation": generation,
        "generation_error": error,
    }
    if is_htmx(request):
        # HTMX only shows successful responses, so the error goes in the page instead.
        response = render(request, "partials/chat_exchange.html", **exchange)
        response.headers["X-DraftGate-Generation"] = "error" if error else "success"
        return response
    return render(
        request,
        "chat.html",
        status_code=status_code if error else 200,
        page_title="Ask a model",
        active_page="chat",
        models=models,
        connection_error=connection_error,
        maximum_prompt_characters=settings.ollama_max_prompt_characters,
        **exchange,
    )
