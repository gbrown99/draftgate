"""Checks what DraftGate depends on, for the status page."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass

from app.config import Settings
from app.formatting import format_bytes
from app.services.ollama_service import (
    OllamaError,
    OllamaModel,
    list_coder_models,
    list_models,
)


@dataclass(frozen=True)
class ServiceStatus:
    name: str
    state: str
    detail: str
    tone: str


def check_services(settings: Settings) -> list[ServiceStatus]:
    return [_check_planner(settings), _check_coder(settings), _check_storage(settings)]


def _check_planner(settings: Settings) -> ServiceStatus:
    return _check_model("Planning model", settings, list_models, settings.planner_model)


def _check_coder(settings: Settings) -> ServiceStatus:
    if not settings.coder_connected:
        return ServiceStatus(
            name="Coding model",
            state="By hand",
            detail="No coding model is connected, so its analysis is pasted in.",
            tone="planned",
        )
    return _check_model("Coding model", settings, list_coder_models, settings.coder_model)


def _check_model(
    name: str,
    settings: Settings,
    list_available: Callable[[Settings], list[OllamaModel]],
    model: str,
) -> ServiceStatus:
    try:
        available = {installed.name for installed in list_available(settings)}
    except OllamaError as error:
        return ServiceStatus(name=name, state="Offline", detail=str(error), tone="next")
    if model not in available:
        return ServiceStatus(
            name=name,
            state="Not installed",
            detail=f"The server is running but doesn't have {model}. Try: ollama pull {model}",
            tone="next",
        )
    return ServiceStatus(name=name, state="Ready", detail=f"{model} is installed.", tone="ready")


def _check_storage(settings: Settings) -> ServiceStatus:
    root = settings.resolved_planning_job_root
    root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(root).free
    has_room = free > settings.planning_extract_max_bytes
    return ServiceStatus(
        name="Job storage",
        state="Ready" if has_room else "Nearly full",
        detail=f"{format_bytes(free)} free for uploaded repositories.",
        tone="ready" if has_room else "next",
    )
