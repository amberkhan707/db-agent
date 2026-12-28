"""Static workspace. Starts independently of PostgreSQL, IFM and the agent."""
import json
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

UI = Path(__file__).resolve().parents[1] / "ui"
API_PORT = int(os.getenv("API_PORT", "8889"))
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.middleware("http")
async def browser_headers(request, call_next):
    response = await call_next(request)
    response.headers.update({
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
            f"connect-src 'self' http://127.0.0.1:{API_PORT} http://localhost:{API_PORT}; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        ),
    })
    return response


@app.get("/")
async def home():
    return FileResponse(UI / "index.html")


@app.get("/ui/config.json")
async def settings():
    return {**json.loads((UI / "config.json").read_text(encoding="utf-8")), "api_port": API_PORT}


app.mount("/ui", StaticFiles(directory=UI, html=True))
