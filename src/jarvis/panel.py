from importlib.resources import files

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse, Response

_PANEL_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self'; connect-src 'self'; media-src blob:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_MEDIA_TYPES = {
    "index.html": "text/html",
    "panel.css": "text/css",
    "panel.js": "text/javascript",
    "mark.png": "image/png",
}


def _asset(name: str) -> Response:
    if name not in _MEDIA_TYPES:
        raise HTTPException(404, "Panel asset not found.")
    content = files("jarvis").joinpath("panel_assets", name).read_bytes()
    return Response(content, media_type=_MEDIA_TYPES[name], headers=_PANEL_HEADERS)


def panel_router() -> APIRouter:
    router = APIRouter(prefix="/panel", include_in_schema=False)

    @router.get("")
    async def redirect_to_panel() -> RedirectResponse:
        return RedirectResponse("/panel/", headers=_PANEL_HEADERS)

    @router.get("/")
    async def panel_document() -> Response:
        return _asset("index.html")

    @router.get("/{asset}")
    async def panel_asset(asset: str) -> Response:
        if asset == "index.html":
            return RedirectResponse("/panel/", headers=_PANEL_HEADERS)
        return _asset(asset)

    return router
