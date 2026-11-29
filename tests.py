from contextlib import closing
from datetime import date
from datetime import timedelta
from fastapi.testclient import TestClient

import main
import pytest
import re


TODAY = date.today()


def days(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


# ---------- fixtures & helpers ----------


@pytest.fixture(autouse=True)
def db_path(tmp_path, monkeypatch):
    """Give every test its own empty database."""
    path = tmp_path / "test.db"
    monkeypatch.setattr(main, "DB_PATH", str(path))
    with closing(main.get_db()) as db:
        db.executescript(main.SCHEMA)
    return path


@pytest.fixture
def client():
    """A browser: keeps its own cookies, doesn't follow redirects."""
    return TestClient(main.app, follow_redirects=False)


@pytest.fixture
def new_client():
    """Factory for additional, independent browsers."""
    return lambda: TestClient(main.app, follow_redirects=False)


def query(sql: str, params=()) -> list:
    with closing(main.get_db()) as db:
        return db.execute(sql, params).fetchall()


def event_form(**overrides) -> dict:
    return {
        "name": "Ann",
        "organizing": "participating",
        "title": "Office Wichteln",
        "gift_date": days(10),
        "draw_date": days(5),
        "budget": "20",
        **overrides,
    }


def create_event(client: TestClient, **overrides) -> tuple[str, str]:
    """Create an event, return (organizer page path, event id)."""
    resp = client.post("/events", data=event_form(**overrides))
    assert resp.status_code == 303
    manage = resp.headers["location"].split("?")[0]
    admin_token = manage.removeprefix("/manage/")
    (event,) = query("SELECT id FROM events WHERE admin_token = ?", (admin_token,))
    return manage, event["id"]


def join(client: TestClient, event_id: str, name: str) -> str:
    """Join an event, return the personal page path."""
    resp = client.post(f"/join/{event_id}", data={"name": name})
    assert resp.status_code == 303, resp.text
    return resp.headers["location"].split("?")[0]


def assignments(event_id: str) -> dict[int, int]:
    rows = query(
        "SELECT id, receiver_id FROM participants WHERE event_id = ?", (event_id,)
    )
    return {r["id"]: r["receiver_id"] for r in rows}


def set_draw_date(event_id: str, value: str) -> None:
    """Move the draw date, bypassing form validation (simulates time passing)."""
    with closing(main.get_db()) as db:
        db.execute("UPDATE events SET draw_date = ? WHERE id = ?", (value, event_id))
        db.commit()


# ---------- creating an event ----------


def test_create_page_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Who is joining in on the fun?" in resp.text


def test_create_event_as_participating_organizer(client):
    resp = client.post("/events", data=event_form())

    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/manage/")
    (event,) = query("SELECT * FROM events")
    assert event["title"] == "Office Wichteln"
    assert event["organizer"] == "Ann"
    assert event["budget"] == 20
    assert event["drawn_at"] is None
    (participant,) = query("SELECT * FROM participants")
    assert participant["name"] == "Ann"
    assert participant["is_organizer"] == 1
    assert client.cookies[f"wichtel_{event['id']}"] == participant["token"]


def test_create_event_as_organizer_only(client):
    resp = client.post("/events", data=event_form(organizing="organizer-only"))

    assert resp.status_code == 303
    assert query("SELECT * FROM participants") == []
    assert not client.cookies


def test_create_event_strips_whitespace_and_allows_empty_budget(client):
    create_event(client, name="  Ann  ", title="  Party ", budget="")

    (event,) = query("SELECT * FROM events")
    assert event["organizer"] == "Ann"
    assert event["title"] == "Party"
    assert event["budget"] is None


def test_draw_and_gift_on_the_same_day_is_allowed(client):
    create_event(client, gift_date=days(3), draw_date=days(3))
    assert len(query("SELECT * FROM events")) == 1


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "   "}, "at least 1 character"),
        ({"title": ""}, "at least 1 character"),
        ({"organizing": "nope"}, "Input should be"),
        ({"gift_date": ""}, "valid date"),
        ({"draw_date": days(-1)}, "be in the past"),
        ({"draw_date": days(11)}, "drawn before the gifts"),
        ({"budget": "-5"}, "greater than or equal to 0"),
        ({"name": "x" * 101}, "at most 100 characters"),
    ],
)
def test_create_event_validation(client, overrides, message):
    resp = client.post("/events", data=event_form(**overrides))

    assert resp.status_code == 422
    assert message in resp.text
    assert query("SELECT * FROM events") == []


def test_create_event_error_keeps_values_and_opens_failing_step(client):
    resp = client.post("/events", data=event_form(title="My Party", draw_date=days(11)))

    assert 'value="My Party"' in resp.text
    assert 'data-start-step="1"' in resp.text


def test_create_event_error_on_first_step_opens_first_step(client):
    resp = client.post("/events", data=event_form(name=""))
    assert 'data-start-step="0"' in resp.text


# ---------- organizer page ----------


def test_manage_page_shows_invite_link(client):
    manage, event_id = create_event(client)

    resp = client.get(manage)

    assert resp.status_code == 200
    assert f"http://testserver/join/{event_id}" in resp.text
    assert "Office Wichteln" in resp.text


def test_manage_page_with_unknown_token_is_404(client):
    resp = client.get("/manage/does-not-exist")

    assert resp.status_code == 404
    assert "find this event" in resp.text


def test_remove_participant(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")
    (bob,) = query("SELECT id FROM participants WHERE name = 'Bob'")

    resp = client.post(f"{manage}/remove/{bob['id']}")

    assert resp.status_code == 303
    names = [r["name"] for r in query("SELECT name FROM participants")]
    assert names == ["Ann"]


def test_remove_participant_of_other_event_does_nothing(client, new_client):
    manage, _ = create_event(client)
    _, other_event = create_event(new_client(), name="Zoe")
    (zoe,) = query("SELECT id FROM participants WHERE event_id = ?", (other_event,))

    client.post(f"{manage}/remove/{zoe['id']}")

    assert len(query("SELECT * FROM participants")) == 2


def test_remove_participant_after_draw_is_refused(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")
    client.post(f"{manage}/draw")
    (bob,) = query("SELECT id FROM participants WHERE name = 'Bob'")

    resp = client.post(f"{manage}/remove/{bob['id']}")

    assert resp.headers["location"].endswith("?error=drawn")
    assert len(query("SELECT * FROM participants")) == 3


# ---------- joining ----------


def test_join_page_renders(client, new_client):
    _, event_id = create_event(client)

    resp = new_client().get(f"/join/{event_id}")

    assert resp.status_code == 200
    assert "You're invited to" in resp.text
    assert "1 person has joined so far." in resp.text


def test_join_unknown_event_is_404(client):
    assert client.get("/join/nope").status_code == 404
    assert client.post("/join/nope", data={"name": "Bob"}).status_code == 404


def test_join_adds_participant_and_sets_cookie(client, new_client):
    _, event_id = create_event(client)
    bob = new_client()

    personal = join(bob, event_id, "Bob")

    (row,) = query("SELECT * FROM participants WHERE name = 'Bob'")
    assert personal == f"/me/{row['token']}"
    assert row["is_organizer"] == 0
    assert bob.cookies[f"wichtel_{event_id}"] == row["token"]


def test_join_page_redirects_if_already_joined(client, new_client):
    _, event_id = create_event(client)
    bob = new_client()
    personal = join(bob, event_id, "Bob")

    resp = bob.get(f"/join/{event_id}")

    assert resp.status_code == 303
    assert resp.headers["location"] == personal


def test_join_page_ignores_cookie_with_unknown_token(client, new_client):
    _, event_id = create_event(client)
    stranger = new_client()
    stranger.cookies.set(f"wichtel_{event_id}", "forged")

    assert stranger.get(f"/join/{event_id}").status_code == 200


@pytest.mark.parametrize("name", ["Ann", "ann", " ANN "])
def test_join_with_taken_name_is_refused(client, new_client, name):
    _, event_id = create_event(client)

    resp = new_client().post(f"/join/{event_id}", data={"name": name})

    assert resp.status_code == 422
    assert "already joined" in resp.text
    assert len(query("SELECT * FROM participants")) == 1


def test_same_name_in_different_events_is_fine(client, new_client):
    _, event_a = create_event(client)
    _, event_b = create_event(new_client(), name="Zoe")

    join(new_client(), event_a, "Bob")
    join(new_client(), event_b, "Bob")


def test_join_with_blank_name_is_refused(client, new_client):
    _, event_id = create_event(client)

    resp = new_client().post(f"/join/{event_id}", data={"name": "  "})

    assert resp.status_code == 422
    assert len(query("SELECT * FROM participants")) == 1


def test_join_after_draw_is_refused(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")
    client.post(f"{manage}/draw")

    late = new_client()
    assert "too late" in late.get(f"/join/{event_id}").text
    resp = late.post(f"/join/{event_id}", data={"name": "Dan"})
    assert resp.status_code == 422
    assert "too late" in resp.text
    assert len(query("SELECT * FROM participants")) == 3


# ---------- participant page ----------


def test_participant_page_before_draw(client, new_client):
    _, event_id = create_event(client)
    personal = join(new_client(), event_id, "Bob")

    resp = new_client().get(personal)

    assert resp.status_code == 200
    assert "Hi Bob!" in resp.text
    assert "You're in!" in resp.text
    assert "Wichtel for" not in resp.text


def test_participant_page_with_unknown_token_is_404(client):
    resp = client.get("/me/nope")

    assert resp.status_code == 404
    assert "find you" in resp.text


# ---------- drawing ----------


def test_manual_draw_with_too_few_people_is_refused(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")

    resp = client.post(f"{manage}/draw")

    assert resp.headers["location"].endswith("?error=too-few")
    (event,) = query("SELECT drawn_at FROM events")
    assert event["drawn_at"] is None
    assert "at least 3 people" in client.get(resp.headers["location"]).text


def test_manual_draw_assigns_everyone(client, new_client):
    manage, event_id = create_event(client)
    for name in ["Bob", "Cid", "Dan", "Eve"]:
        join(new_client(), event_id, name)

    resp = client.post(f"{manage}/draw")

    assert resp.status_code == 303
    (event,) = query("SELECT drawn_at FROM events")
    assert event["drawn_at"] is not None
    pairs = assignments(event_id)
    assert all(giver != receiver for giver, receiver in pairs.items())
    assert sorted(pairs.values()) == sorted(pairs)  # everyone receives once


def test_drawing_twice_keeps_the_first_result(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")
    client.post(f"{manage}/draw")
    first = assignments(event_id)

    resp = client.post(f"{manage}/draw")

    assert resp.headers["location"] == manage
    assert assignments(event_id) == first


def test_everyone_sees_their_own_match(client, new_client):
    manage, event_id = create_event(client)
    pages = {name: join(new_client(), event_id, name) for name in ["Bob", "Cid"]}
    client.post(f"{manage}/draw")

    seen = {}
    for name, page in pages.items():
        text = new_client().get(page).text
        seen[name] = text.split('gift-tag-name">')[1].split("<")[0]
    text = client.get(manage).text
    seen["Ann"] = text.split('gift-tag-name">')[1].split("<")[0]

    assert all(giver != receiver for giver, receiver in seen.items())
    assert sorted(seen.values()) == ["Ann", "Bob", "Cid"]


def test_organizer_only_does_not_see_pairs(client, new_client):
    manage, event_id = create_event(client, organizing="organizer-only")
    for name in ["Bob", "Cid", "Dan"]:
        join(new_client(), event_id, name)
    client.post(f"{manage}/draw")

    text = client.get(manage).text

    assert "gift-tag-name" not in text
    assert "pairs stay a secret" in text


def test_draw_happens_automatically_on_draw_date(client, new_client):
    _, event_id = create_event(client)
    bob = join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")
    set_draw_date(event_id, TODAY.isoformat())

    resp = new_client().get(bob)

    assert "You are the Wichtel for" in resp.text
    assert None not in assignments(event_id).values()


def test_draw_waits_for_enough_people_after_draw_date(client, new_client):
    _, event_id = create_event(client)
    bob = join(new_client(), event_id, "Bob")
    set_draw_date(event_id, days(-1))

    text = new_client().get(bob).text
    assert "draw date has passed" in text
    assert None in assignments(event_id).values()

    # joining is still possible, and the third person triggers the draw
    join(new_client(), event_id, "Cid")
    assert "You are the Wichtel for" in new_client().get(bob).text


def test_draw_does_not_happen_before_draw_date(client, new_client):
    manage, event_id = create_event(client)
    join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")

    client.get(manage)

    (event,) = query("SELECT drawn_at FROM events")
    assert event["drawn_at"] is None


@pytest.mark.parametrize("size", [3, 4, 7, 20])
def test_draw_is_always_a_single_circle(client, new_client, size):
    """Repeat the draw many times: nobody gifts themselves and there are no
    closed sub-groups (following the chain from anyone visits everyone)."""
    for _ in range(50):
        _, event_id = create_event(new_client())
        for i in range(size - 1):
            join(new_client(), event_id, f"P{i}")
        with closing(main.get_db()) as db:
            assert main.draw(db, event_id)

        pairs = assignments(event_id)
        start = next(iter(pairs))
        current, visited = start, set()
        while current not in visited:
            visited.add(current)
            current = pairs[current]
        assert current == start
        assert visited == set(pairs)


# ---------- search engines ----------


def test_robots_txt_disallows_everything(client):
    resp = client.get("/robots.txt")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text == "User-agent: *\nDisallow: /\n"


@pytest.mark.parametrize(
    "path", ["/", "/robots.txt", "/static/style.css", "/manage/nope", "/me/nope"]
)
def test_every_response_has_noindex_header(client, path):
    assert client.get(path).headers["X-Robots-Tag"] == "noindex"


def test_noindex_header_on_redirects(client):
    resp = client.post("/events", data=event_form())

    assert resp.status_code == 303
    assert resp.headers["X-Robots-Tag"] == "noindex"


def test_pages_have_noindex_meta_tag(client, new_client):
    manage, event_id = create_event(client)
    personal = join(new_client(), event_id, "Bob")
    meta = '<meta name="robots" content="noindex" />'

    for path in ["/", manage, f"/join/{event_id}", personal, "/manage/nope"]:
        assert meta in new_client().get(path).text, path


# ---------- privacy ----------


@pytest.mark.parametrize(
    "path", ["/", "/robots.txt", "/static/style.css", "/manage/nope", "/me/nope"]
)
def test_every_response_has_no_referrer_policy(client, path):
    assert client.get(path).headers["Referrer-Policy"] == "no-referrer"


def test_pages_and_redirects_are_not_cached(client, new_client):
    resp = client.post("/events", data=event_form())
    assert resp.headers["Cache-Control"] == "no-store"

    manage = resp.headers["location"]
    _, event_id = create_event(client)
    personal = join(new_client(), event_id, "Bob")
    for path in ["/", manage, f"/join/{event_id}", personal, "/manage/nope"]:
        assert new_client().get(path).headers["Cache-Control"] == "no-store", path


def test_static_files_may_be_cached(client):
    for path in ["/static/style.css", "/static/main.js"]:
        assert "no-store" not in client.get(path).headers.get("Cache-Control", "")


def test_fonts_are_self_hosted(client):
    page = client.get("/").text
    css = client.get("/static/style.css").text

    assert "googleapis" not in page
    assert "gstatic" not in page
    assert "url(" in css
    for url in re.findall(r'url\("([^"]+)"\)', css):
        assert not url.startswith(("http:", "https:", "//")), url
        assert client.get(f"/static/{url}").status_code == 200, url


# ---------- link previews ----------


def preview(html: str) -> dict[str, str]:
    """Collect the meta tags link previews read: og:*, twitter:*, description."""
    tags = re.findall(
        r'<meta\s+(?:property|name)="((?:og|twitter):\w+|description)"'
        r'\s+content="([^"]*)"',
        html,
    )
    return dict(tags)


def test_personal_and_organizer_previews_reveal_nothing(client, new_client):
    manage, event_id = create_event(client, title="Secret Office Party")
    bob = join(new_client(), event_id, "Bob")
    join(new_client(), event_id, "Cid")
    client.post(f"{manage}/draw")

    for path in [manage, bob]:
        tags = preview(new_client().get(path).text)
        assert tags["og:title"] == "Wichtel", path
        assert tags["og:description"] == tags["description"], path
        text = " ".join(tags.values())
        for secret in ["Ann", "Bob", "Cid", "Secret Office Party"]:
            assert secret not in text, (path, secret)


def test_invitation_preview_names_the_event(client, new_client):
    _, event_id = create_event(client, title='Ann\'s "Big" Party')

    tags = preview(new_client().get(f"/join/{event_id}").text)

    # quotes in the title are escaped, so they can't break out of the attribute
    assert tags["og:title"] == "You're invited: Ann&#39;s &#34;Big&#34; Party"
    assert "Join the secret santa" in tags["og:description"]
    assert tags["og:description"] == tags["description"]


def test_every_page_has_preview_tags(client):
    for path in ["/", "/manage/nope"]:
        tags = preview(client.get(path).text)
        assert {"og:title", "og:description", "og:type", "description"} <= set(tags)


# ---------- helpers ----------


def test_nice_date():
    assert main.nice_date("2026-12-24") == "Thu, 24 Dec 2026"
    assert main.nice_date(date(2026, 1, 5)) == "Mon, 5 Jan 2026"
    assert main.nice_date("2026-12-24T18:30:00") == "Thu, 24 Dec 2026"
