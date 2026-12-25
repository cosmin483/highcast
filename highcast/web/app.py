"""Dashboard: FastAPI serving server-rendered pages with small SVG charts."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import json
import re
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import db
from ..config import settings
from . import data

HERE = Path(__file__).parent
app = FastAPI(title="Highcast", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
COOKIE = "highcast_session"


def _token() -> str:
    return hmac.new(settings.dashboard_password.encode(), b"highcast-session-v1", hashlib.sha256).hexdigest()


@app.middleware("http")
async def auth(request: Request, call_next):
    path = request.url.path
    if (not settings.dashboard_password or path.startswith("/static") or path == "/login"
            or hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())):
        return await call_next(request)
    return RedirectResponse("/login", status_code=303)


@app.on_event("startup")
def _startup() -> None:
    db.migrate()


# ---- template helpers ---------------------------------------------------------------------------

def _ago(ts) -> str:
    if ts is None or (isinstance(ts, float) and pd.isna(ts)):
        return "never"
    s = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(ts).tz_convert("UTC")).total_seconds()
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{round(s / 60)} min ago"
    if s < 129600:
        return f"{round(s / 3600)} h ago"
    return f"{round(s / 86400)} days ago"


def _pct(v, digits=0) -> str:
    return "–" if v is None or pd.isna(v) else f"{v * 100:.{digits}f}%"


def _money(v, signed=False) -> str:
    if v is None or pd.isna(v):
        return "–"
    sign = "−" if v < 0 else ("+" if signed and v > 0 else "")
    return f"{sign}${abs(v):,.2f}"


templates.env.filters.update({"ago": _ago, "pct": _pct, "money": _money,
                              "tojson_safe": lambda v: json.dumps(v, default=str)})


def render(request: Request, name: str, page: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"page": page, "protected": bool(settings.dashboard_password),
                                                      **ctx})


# ---- pages ----------------------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def overview(request: Request):
    items = data.upcoming()
    dates = sorted({i["date"] for i in items})
    groups = [{"date": d, "label": data.nice_date(d), "items": [i for i in items if i["date"] == d]} for d in dates]
    return render(request, "overview.html", "forecasts", groups=groups, head=data.headline())


@app.get("/city/{icao}", response_class=HTMLResponse)
def city(request: Request, icao: str):
    c = data.city(icao.upper())
    if c is None:
        return render(request, "missing.html", "forecasts", what=f"station {icao.upper()}")
    return render(request, "city.html", "forecasts", c=c)


@app.get("/accuracy", response_class=HTMLResponse)
def accuracy(request: Request):
    return render(request, "accuracy.html", "accuracy", a=data.accuracy())


@app.get("/bets", response_class=HTMLResponse)
def bets(request: Request):
    return render(request, "bets.html", "bets", b=data.bets())


@app.get("/pipeline", response_class=HTMLResponse)
def pipeline(request: Request):
    return render(request, "pipeline.html", "pipeline", p=data.pipeline())


@app.get("/report/{name}", response_class=HTMLResponse)
def report(request: Request, name: str):
    path = settings.reports_dir / Path(name).name
    if not path.exists() or path.suffix != ".md":
        return render(request, "missing.html", "accuracy", what="that report")
    return render(request, "report.html", "accuracy", body=markdown(path.read_text(encoding="utf-8")))


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, wrong: int = 0):
    return templates.TemplateResponse(request, "login.html", {"wrong": bool(wrong)})


@app.post("/login")
def login(password: str = Form("")):
    if settings.dashboard_password and hmac.compare_digest(password, settings.dashboard_password):
        res = RedirectResponse("/", status_code=303)
        res.set_cookie(COOKIE, _token(), max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
        return res
    return RedirectResponse("/login?wrong=1", status_code=303)


@app.post("/logout")
def logout():
    res = RedirectResponse("/login", status_code=303)
    res.delete_cookie(COOKIE)
    return res


@app.get("/healthz")
def healthz() -> Response:
    return Response("ok", media_type="text/plain")


# ---- tiny markdown renderer for the model reports ------------------------------------------------

def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return re.sub(r"\*(.+?)\*", r"<em>\1</em>", s)


def markdown(md: str) -> str:
    out, lines, i = [], md.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            out.append(f"<h{level + 1}>{_inline(line[level:].strip())}</h{level + 1}>")
        elif line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                if not re.fullmatch(r"\|[\s\-|:]+\|", lines[i]):
                    rows.append([c.strip() for c in lines[i].strip("|").split("|")])
                i += 1
            head, *body = rows
            out.append("<div class='table-wrap'><table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head)
                       + "</tr></thead><tbody>" + "".join(
                "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in body) + "</tbody></table></div>")
            continue
        elif line.startswith("- "):
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(f"<li>{_inline(lines[i][2:])}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue
        elif line.strip():
            out.append(f"<p>{_inline(line)}</p>")
        i += 1
    return "\n".join(out)
