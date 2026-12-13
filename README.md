# Media Tracker

The family watch list: one shared library of films, TV, audiobooks, radio
drama and whatever else, with each person's own Up next, watched, ratings and
hearts on top. Built on the python-webserver template (Starlette, one
encrypted SQLite file, link login, invite links, API keys, MCP, Docker).

## Run it

```bash
scripts/run.sh          # sets up .venv, starts the server, prints the URL
scripts/login.sh        # a one-time login link for the owner
```

For plain `http://localhost`, `server.secure_cookies` must be `false` in
`config/config.yaml` (it is in this checkout).

## Bring the old app's data across

```bash
scripts/run.sh manage import-legacy ../.old-MediaTracker/data --dry-run
scripts/run.sh manage import-legacy ../.old-MediaTracker/data
```

The import does four things:

- It recreates every old account by name. halo becomes the owner and admin; the rest are users.
- The old shared status, rating and heart become halo's own, and the old queue order becomes halo's "Up next" playlist.
- It copies the Discover catalogue, the age ratings, the IMDb table and the poster cache into `<app dir>/shared/`.
- It prints a fresh login link for each person.

The library goes into an instance (see below). With one instance, no flag is needed; with several, add `--instance <id>` (`manage list-instances` shows the ids). Who became whom is kept in that instance's `storage/legacy/`.

Running it again changes nothing. Links expire after `auth.login_token_ttl_seconds`, but the Users screen can issue new ones at any time.

## Where the data lives

One server can host several instances, each a separate family with its own accounts and library (the owner manages them on the Instances screen). Under the app dir (`~/.config/media-tracker/`, or `docker.data_dir` in Docker):

| Path | What it holds |
|---|---|
| `control.db` | The owner's own account, the list of instances, ProjectPortal's control key |
| `instances/<id>/app.db` | One instance's accounts, titles, lists and settings |
| `instances/<id>/storage/` | That instance's own files (the legacy import's report) |
| `instances/<id>/logs/` | That instance's activity log |
| `shared/` | Public reference data every instance reads: the Discover catalogue, age ratings, IMDb tables and the poster cache. Rebuildable from the web, so `manage backup` leaves it out |
| `logs/` | The owner's (control) activity log |

A server from before instances moves its `app.db` and `storage/` into the first instance on its first start, and keeps the old database as `app.db.before-instances-<time>`. It then moves the reference data out of that instance into `shared/`. Back up the whole app dir before that first start; `scripts/run.sh manage migrate-instances --dry-run` (server stopped) shows the plan.

The background jobs follow the same split: the IMDb, catalogue and age-rating jobs keep `shared/` fresh for everyone; filling in titles and Apple TV links run per instance, and the Jobs screen shows only the caller's own.

## Settings worth knowing

| Setting | What it does |
|---|---|
| `providers.tmdb_api_key` | Best film and TV matches and posters. Without it, lookups use Wikipedia, TVmaze, Open Library and iTunes. |
| `providers.network: false` | Keeps the app entirely offline. |
| `images.allow_hosts` | The only hosts posters are fetched from. Pages only ever load them from this server. |
| `library.restore_days` | How long a deleted title stays in Trash. |
| `jobs.*` | How often IMDb scores and Apple TV links refresh. |

## How the library screen works

- **The URL is the query.** For example: `#library/movie/queue?genre=all:Crime,Drama&year=1940..1959&sort=-imdb,title&group=decade:desc`.
  - Every scope (All, Movies, TV…) and list (Up next, Watched, Everything, Trash) remembers its own last query on your account.
  - So a filter set in Movies never empties TV.
- **Every active filter is a chip** with its own ×. Clear all resets filters, search, sort and grouping.
- **Sort is up to three keys**, each with its own direction. Missing values always sort last, and ties break by title.
  - Grouping is separate and off by default.
- **Cards show what you choose.** Customize sets the fields, the buttons, their order, the layout and the size, saved on your account.
  - Buttons are labelled. On narrow cards they fold to 44px icons.
- **Saved views** are one-tap pills holding a query plus a card layout.
- **Admins can switch "Showing" in the navbar** to look after someone else's lists.

## Shared library (optional)

Titles are always shared. Statuses, ratings, hearts, notes, playlists, saved views, suggestions and Discover verdicts are each person's own, unless an instance turns on the shared library.

- **Off by default.** Turn it on from the **Shared library** card on the Users screen (owner or instance admin) or with `admin_set_shared_library`.
- **One account is the hub.** Every other enabled person's account is mirrored with it, two-way, within about a minute, including people who join later.
  - What reaches the hub goes on to everyone else, so the instance keeps one library.
  - The owner's seat and service accounts are never included.
- **Leaving someone out:** delete their shared library mirror from their Mirrors card. They stay out until the hub changes.
- **From the command line:**

```bash
python -m app manage shared-library --name "Library" --move-seat-library
```

  - `--name` makes a new admin account as the hub and prints its login link. `--user-id 3` uses an existing account instead, and `--off` turns the shared library off.
  - `--move-seat-library` first moves what the owner's seat keeps for itself to the hub. A server moved to instances had the old owner's library on the seat.
- Turning it off or changing the hub keeps the mirrors already made.
- Where someone already had their own status on a title before joining, the mirror keeps theirs for that title.

## Tests

```bash
.venv/bin/python -m unittest discover app/tests
node tests/js/run.mjs        # or open tests/js/index.html in a browser
```

## Docker

```bash
docker/run.sh
scripts/login.sh --docker
```

The container keeps its state in `docker.data_dir` (`./data`). To import the
old data into the container's database, import into a local app directory
first and copy that directory to `./data`. You can also run the import inside
the container with the old data mounted read-only.
