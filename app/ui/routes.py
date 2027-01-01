from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.auth.security import get_optional_user
from app.config import get_settings
from app.db.models import User

router = APIRouter(tags=["ui"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _render(request: Request, name: str, user: User | None, page: str):
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    settings = get_settings()
    return templates.TemplateResponse(
        request=request,
        name=name,
        context={
            "user": user,
            "page": page,
            "rtmp_port": settings.rtmp_port,
            "srt_port": settings.srt_port,
            "http_port": settings.http_port,
        },
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: User | None = Depends(get_optional_user)):
    if user:
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request=request, name="login.html", context={})


@router.get("/", response_class=HTMLResponse)
def mcr_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "mcr.html", user, "mcr")


@router.get("/rundown", response_class=HTMLResponse)
def rundown_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "rundown.html", user, "rundown")


@router.get("/mam", response_class=HTMLResponse)
def mam_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "mam.html", user, "mam")


@router.get("/cg", response_class=HTMLResponse)
def cg_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "cg.html", user, "cg")


@router.get("/live", response_class=HTMLResponse)
def live_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "live_ingest.html", user, "live")


@router.get("/relay", response_class=HTMLResponse)
def relay_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "relay.html", user, "relay")


@router.get("/destinations", response_class=HTMLResponse)
def destinations_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "destinations.html", user, "destinations")


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User | None = Depends(get_optional_user)):
    return _render(request, "settings.html", user, "settings")
