"""Public UI shell. All incident data stays behind the existing authenticated API."""
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse

ASSETS = Path(__file__).with_name("ui")


def pages(*, replay=False):
    routes = APIRouter(include_in_schema=False)

    shell = (ASSETS / "index.html").read_text(encoding="utf-8")
    if replay:
        shell = shell.replace("LAB　/　EOS", "合成 lab 回放　/　EOS").replace('href="/monitor"', 'href="/incidents"')

    @routes.get("/incidents")
    def page():
        return HTMLResponse(shell,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"})

    @routes.get("/incidents/ui.css")
    def css():
        return FileResponse(ASSETS / "ui.css", media_type="text/css")

    @routes.get("/incidents/ui.js")
    def js():
        return FileResponse(ASSETS / "ui.js", media_type="application/javascript")

    return routes
