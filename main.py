from contextlib import asynccontextmanager
from contextlib import closing
from datetime import date
from datetime import datetime
from fastapi import FastAPI
from fastapi import Form
from fastapi import Request
from fastapi.responses import PlainTextResponse
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from typing import Annotated
from typing import Literal

import os
import secrets
import sqlite3


DB_PATH = os.environ.get("WICHTEL_DB", "wichtel.db")
MIN_PARTICIPANTS = 3
COOKIE_MAX_AGE = 60 * 60 * 24 * 365

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id           TEXT PRIMARY KEY,      -- public, part of the invitation link
    admin_token  TEXT NOT NULL UNIQUE,  -- secret, part of the organizer link
    title        TEXT NOT NULL,
    organizer    TEXT NOT NULL,
    gift_date    TEXT NOT NULL,         -- ISO "YYYY-MM-DD"
    draw_date    TEXT NOT NULL,         -- ISO "YYYY-MM-DD"
    budget       INTEGER,
    drawn_at     TEXT,                  -- set once the names are drawn
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (draw_date <= gift_date)
);

CREATE TABLE IF NOT EXISTS participants (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    name          TEXT NOT NULL COLLATE NOCASE,
    token         TEXT NOT NULL UNIQUE,  -- secret, part of the personal link
    is_organizer  INTEGER NOT NULL DEFAULT 0,
    receiver_id   INTEGER REFERENCES participants(id),
    joined_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (event_id, name)
);
"""


class EventForm(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    organizing: Literal["participating", "organizer-only"]
    title: str = Field(min_length=1, max_length=100)
    gift_date: date
    draw_date: date
    budget: int | None = Field(default=None, ge=0)

    @field_validator("name", "title", mode="before")
    @classmethod
    def strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    # an empty number input is submitted as "", so turn it into None
    @field_validator("budget", mode="before")
    @classmethod
    def empty_budget_is_none(cls, v):
        return None if v == "" else v

    @field_validator("draw_date")
    @classmethod
    def draw_not_in_past(cls, v: date) -> date:
        if v < date.today():
            raise ValueError("The draw date can't be in the past.")
        return v

    @model_validator(mode="after")
    def draw_before_gifts(self):
        if self.draw_date > self.gift_date:
            raise ValueError("Names have to be drawn before the gifts are exchanged.")
        return self


class JoinForm(BaseModel):
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def strip(cls, v):
        return v.strip() if isinstance(v, str) else v


def form_errors(exc: ValidationError) -> dict[str, str]:
    """Map pydantic errors to {field: message}; model-level errors go to "_"."""
    errors: dict[str, str] = {}
    for err in exc.errors():
        field = str(err["loc"][0]) if err["loc"] else "_"
        msg = err["msg"].removeprefix("Value error, ")
        errors.setdefault(field, msg)
    return errors


def get_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def new_token() -> str:
    return secrets.token_urlsafe(16)


def get_event_by_admin(db: sqlite3.Connection, admin_token: str) -> sqlite3.Row:
    event = db.execute(
        "SELECT * FROM events WHERE admin_token = ?", (admin_token,)
    ).fetchone()
    if not event:
        raise HTTPException(404, "We couldn't find this event.")
    return maybe_draw(db, event)


def get_event(db: sqlite3.Connection, event_id: str) -> sqlite3.Row:
    event = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if not event:
        raise HTTPException(404, "We couldn't find this event.")
    return maybe_draw(db, event)


def get_participants(db: sqlite3.Connection, event_id: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM participants WHERE event_id = ? ORDER BY joined_at, id",
        (event_id,),
    ).fetchall()


def receiver_name(
    db: sqlite3.Connection, participant: sqlite3.Row | None
) -> str | None:
    if not participant or participant["receiver_id"] is None:
        return None
    row = db.execute(
        "SELECT name FROM participants WHERE id = ?", (participant["receiver_id"],)
    ).fetchone()
    return row["name"] if row else None


def draw(db: sqlite3.Connection, event_id: str) -> bool:
    """Draw the names for an event. Returns False if there aren't enough people."""
    ids = [p["id"] for p in get_participants(db, event_id)]
    if len(ids) < MIN_PARTICIPANTS:
        return False

    # claim the draw first so two concurrent requests can't both draw
    claimed = db.execute(
        "UPDATE events SET drawn_at = ? WHERE id = ? AND drawn_at IS NULL",
        (datetime.now().isoformat(timespec="seconds"), event_id),
    ).rowcount
    if not claimed:
        db.rollback()
        return False

    # shuffle everyone into one big circle: each person gifts the next one,
    # which guarantees nobody draws themselves
    secrets.SystemRandom().shuffle(ids)
    db.executemany(
        "UPDATE participants SET receiver_id = ? WHERE id = ?",
        [(ids[(i + 1) % len(ids)], giver) for i, giver in enumerate(ids)],
    )
    db.commit()
    return True


def maybe_draw(db: sqlite3.Connection, event: sqlite3.Row) -> sqlite3.Row:
    """Perform the draw if its date has come. Returns the (possibly updated) event."""
    if event["drawn_at"] or date.fromisoformat(event["draw_date"]) > date.today():
        return event
    if draw(db, event["id"]):
        return db.execute(
            "SELECT * FROM events WHERE id = ?", (event["id"],)
        ).fetchone()
    return event


@asynccontextmanager
async def lifespan(app: FastAPI):
    with closing(get_db()) as db:
        db.executescript(SCHEMA)
    yield


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


# every page is reachable only through secret links, so keep them private
@app.middleware("http")
async def privacy_headers(request: Request, call_next):
    response = await call_next(request)
    # keep search engines out
    response.headers["X-Robots-Tag"] = "noindex"
    # never pass the secret URL on to other sites
    response.headers["Referrer-Policy"] = "no-referrer"
    # don't let browsers or proxies keep copies of pages (e.g. someone's match);
    # static assets hold nothing secret and may be cached
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt() -> str:
    return "User-agent: *\nDisallow: /\n"


def nice_date(value: str | date) -> str:
    if isinstance(value, str):
        value = date.fromisoformat(value[:10])
    return value.strftime("%a, %-d %b %Y")


templates.env.filters["nice_date"] = nice_date


def participant_cookie(event_id: str) -> str:
    return f"wichtel_{event_id}"


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    return templates.TemplateResponse(
        request, "error.html", {"message": exc.detail}, status_code=exc.status_code
    )


@app.get("/")
def create_page(request: Request):
    return templates.TemplateResponse(
        request, "create.html", {"values": {}, "errors": {}, "today": date.today()}
    )


@app.post("/events")
def create_event(
    request: Request,
    name: Annotated[str, Form()] = "",
    organizing: Annotated[str, Form()] = "",
    title: Annotated[str, Form()] = "",
    gift_date: Annotated[str, Form()] = "",
    draw_date: Annotated[str, Form()] = "",
    budget: Annotated[str, Form()] = "",
):
    values = {
        "name": name,
        "organizing": organizing,
        "title": title,
        "gift_date": gift_date,
        "draw_date": draw_date,
        "budget": budget,
    }
    try:
        form = EventForm.model_validate(values)
    except ValidationError as exc:
        return templates.TemplateResponse(
            request,
            "create.html",
            {"values": values, "errors": form_errors(exc), "today": date.today()},
            status_code=422,
        )

    event_id, admin_token = secrets.token_urlsafe(8), new_token()
    participant_token = new_token()
    with closing(get_db()) as db:
        db.execute(
            """
            INSERT INTO events
                (id, admin_token, title, organizer, gift_date, draw_date, budget)
            VALUES
                (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                admin_token,
                form.title,
                form.name,
                form.gift_date.isoformat(),
                form.draw_date.isoformat(),
                form.budget,
            ),
        )
        if form.organizing == "participating":
            db.execute(
                """
                INSERT INTO participants (event_id, name, token, is_organizer)
                VALUES (?, ?, ?, 1)
                """,
                (event_id, form.name, participant_token),
            )
        db.commit()

    resp = RedirectResponse(f"/manage/{admin_token}?new=1", status_code=303)
    if form.organizing == "participating":
        resp.set_cookie(
            participant_cookie(event_id),
            participant_token,
            max_age=COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
        )
    return resp


@app.get("/manage/{admin_token}")
def manage_page(request: Request, admin_token: str, new: bool = False, error: str = ""):
    with closing(get_db()) as db:
        event = get_event_by_admin(db, admin_token)
        participants = get_participants(db, event["id"])
        me = next((p for p in participants if p["is_organizer"]), None)
        my_receiver = receiver_name(db, me)

    return templates.TemplateResponse(
        request,
        "manage.html",
        {
            "event": event,
            "participants": participants,
            "me": me,
            "my_receiver": my_receiver,
            "invite_url": request.url_for("join_page", event_id=event["id"]),
            "min_participants": MIN_PARTICIPANTS,
            "draw_due": date.fromisoformat(event["draw_date"]) <= date.today(),
            "is_new": new,
            "error": error,
        },
    )


@app.post("/manage/{admin_token}/draw")
def draw_now(admin_token: str):
    with closing(get_db()) as db:
        event = get_event_by_admin(db, admin_token)
        if not event["drawn_at"] and not draw(db, event["id"]):
            return RedirectResponse(
                f"/manage/{admin_token}?error=too-few", status_code=303
            )
    return RedirectResponse(f"/manage/{admin_token}", status_code=303)


@app.post("/manage/{admin_token}/remove/{participant_id}")
def remove_participant(admin_token: str, participant_id: int):
    with closing(get_db()) as db:
        event = get_event_by_admin(db, admin_token)
        if event["drawn_at"]:
            return RedirectResponse(
                f"/manage/{admin_token}?error=drawn", status_code=303
            )
        db.execute(
            "DELETE FROM participants WHERE id = ? AND event_id = ?",
            (participant_id, event["id"]),
        )
        db.commit()
    return RedirectResponse(f"/manage/{admin_token}", status_code=303)


@app.get("/join/{event_id}")
def join_page(request: Request, event_id: str):
    with closing(get_db()) as db:
        event = get_event(db, event_id)
        # already joined from this browser? go straight to the personal page
        token = request.cookies.get(participant_cookie(event_id))
        if (
            token
            and db.execute(
                "SELECT 1 FROM participants WHERE token = ? AND event_id = ?",
                (token, event_id),
            ).fetchone()
        ):
            return RedirectResponse(f"/me/{token}", status_code=303)
        count = len(get_participants(db, event_id))

    return templates.TemplateResponse(
        request,
        "join.html",
        {"event": event, "count": count, "values": {}, "errors": {}},
    )


@app.post("/join/{event_id}")
def join_event(request: Request, event_id: str, name: Annotated[str, Form()] = ""):
    with closing(get_db()) as db:
        event = get_event(db, event_id)
        count = len(get_participants(db, event_id))

        def fail(errors: dict[str, str]):
            return templates.TemplateResponse(
                request,
                "join.html",
                {
                    "event": event,
                    "count": count,
                    "values": {"name": name},
                    "errors": errors,
                },
                status_code=422,
            )

        if event["drawn_at"]:
            return fail({"_": "Too late, the names have already been drawn."})
        try:
            form = JoinForm(name=name)
        except ValidationError as exc:
            return fail(form_errors(exc))

        token = new_token()
        try:
            db.execute(
                "INSERT INTO participants (event_id, name, token) VALUES (?, ?, ?)",
                (event_id, form.name, token),
            )
            db.commit()
        except sqlite3.IntegrityError:
            return fail({
                "name": f"Someone called {form.name} already joined. "
                "Add an initial so people can tell you apart."
            })

    resp = RedirectResponse(f"/me/{token}?new=1", status_code=303)
    resp.set_cookie(
        participant_cookie(event_id),
        token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return resp


@app.get("/me/{token}")
def participant_page(request: Request, token: str, new: bool = False):
    with closing(get_db()) as db:
        me = db.execute(
            "SELECT * FROM participants WHERE token = ?", (token,)
        ).fetchone()
        if not me:
            raise HTTPException(404, "We couldn't find you. Is the link complete?")
        event = get_event(db, me["event_id"])
        # the draw may have just happened, so re-read the assignment
        me = db.execute(
            "SELECT * FROM participants WHERE id = ?", (me["id"],)
        ).fetchone()
        participants = get_participants(db, event["id"])
        receiver = receiver_name(db, me)

    return templates.TemplateResponse(
        request,
        "participant.html",
        {
            "event": event,
            "me": me,
            "receiver": receiver,
            "participants": participants,
            "min_participants": MIN_PARTICIPANTS,
            "draw_due": date.fromisoformat(event["draw_date"]) <= date.today(),
            "personal_url": request.url_for("participant_page", token=token),
            "is_new": new,
        },
    )
