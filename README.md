# Wichtel

A tiny, self-hosted, secret santa for you & your friends. No accounts:
everyone gets an unguessable link instead.

```sh
uv run fastapi dev
```

## How it works

1. Anyone creates an event on `/` and becomes its organizer (just organizing,
   or organizing and participating).
2. The organizer lands on `/manage/<key>`, which is their private page. It holds
   the invitation link (`/join/<event>`) to share.
3. People join with just a name and get a personal page (`/me/<token>`).
4. On the draw date, names are drawn automatically the next time anyone opens a
   page of the event. The organizer can also draw early. At least 3 people are
   needed. After the draw, nobody can join anymore.

## Tests

```sh
uv run --group test pytest tests.py
```

## Docker

```sh
docker build -t wichtel .
docker run -d -p 8000:8000 -v wichtel-data:/data wichtel
```

The SQLite database lives at `/data/wichtel.db` (configurable via `WICHTEL_DB`),
so keep `/data` on a volume. Behind a reverse proxy, forward the `Host` and
`X-Forwarded-Proto` headers so invitation links point to the public URL.
