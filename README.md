# Mímir

A self-hosted MCP server that gives every AI agent one shared, searchable
memory per project: code changes, requirements, reminders and decisions.
Agents connect over HTTP with their own token; people browse and edit the
same memory in a web UI.

It is for private projects. Work projects are not a goal of it and are kept
out of it; that is a decision recorded in its own memory, not a missing
feature.

The design is in the spec (v0.1, 9 Dec 2026). This repository is at
**milestone 6 of 6**: everything in the spec's v1 is built.

| Milestone | State |
|---|---|
| 1. Core: Compose, schema and migrations, token auth, create/get/update/status tools, keyword search | **done** |
| 2. Briefing: `get_briefing`, due and snooze logic, path globs, briefing resource | **done** |
| 3. Semantic search: embedding providers and worker, HNSW, RRF merge, `ask` | **done**; not yet run against the real model |
| 4. Commits: reported by a pre-push hook, the four linking rules, commit triggers, `recent_commits` | **done** (rewritten: no server-side repository) |
| 5. Web UI: the six screens, history diff and restore, trash, archive | **done** |
| 6. Hardening: testcontainers suite, nightly backup, client setup docs | **done** |

## Run it

On the home PC, with Docker:

```bash
cp .env.example .env      # then fill in the three secrets
docker compose up -d --build
```

This starts the app on `127.0.0.1:8000` (MCP at `/mcp`, web UI at `/`),
Postgres with pgvector, and the nightly backup. Migrations run when the app
starts. On an empty database,
`BOOTSTRAP_ADMIN_TOKEN` becomes the first admin client: sign in to the web UI
with it.

Search is keyword-only out of the box (`EMBED_PROVIDER=none`). That is
enough for a small memory; search by meaning pays off once there are hundreds
of entries in different wording or languages. To add it, start Ollama on the
GPU (needs the NVIDIA Container Toolkit) and pull the model (about 640 MB):

```bash
docker compose --profile semantic up -d
docker compose exec ollama ollama pull qwen3-embedding:0.6b
```

Then remove `EMBED_PROVIDER=none` from `.env` and run
`docker compose up -d mimir`; the worker embeds every entry. Until the
model answers, search stays keyword-only and says `semantic: false`; the line
above your name in the web UI shows which, and why. If that model is not
available, use `EMBED_MODEL=bge-m3` (also 1024 dimensions).

Publish it inside the tailnet only:

```bash
tailscale serve --bg 8000
```

Then set `PUBLIC_URL` in `.env` to the `https://<machine>.<tailnet>.ts.net`
address and restart. The server rejects requests whose `Host` is neither
localhost nor that name.

## Connect an agent

Create a token on **Clients & tokens** in the web UI (it is shown once), or
from a shell:

```bash
docker compose exec mimir mimir client claude-code-laptop
```

Claude Code:

```bash
claude mcp add --transport http mimir https://<machine>.<tailnet>.ts.net/mcp \
  --header "Authorization: Bearer mm_…"
```

Cursor and other clients take the same URL and header. **[docs/clients.md](docs/clients.md)**
has the setup for Claude Code (user scope, or a shared `.mcp.json` without
the token in it), Cursor and Python, and what each error means.

Leave the token without a default project. Agents then pass the project on
every call, and a forgotten one is an error rather than an entry filed under
the wrong project.

**Every repository, no setup per repository:** put the general snippet in
`~/.claude/CLAUDE.md`, which Claude Code loads in every folder (print it with
`mimir snippet`, or copy it from [docs/clients.md](docs/clients.md)). It
tells agents that the project is the repository's folder name, to add it with
`create_project` if it is missing, and to start every task with
`get_briefing`. A new folder in VS Code then gets its project on the first
task.

**One repository, a chosen name:** open the project in the web UI and press
**Agent setup**. It has the snippet naming that project, for the repository's
`CLAUDE.md` or `AGENTS.md`, and the **commit hook** setup, below.

## Krea queue

Prompts for Krea, the picture generator on the owner's PC, wait in Mímir until
there is time for them. Agents add them (`krea_add`), or you do on the **Krea
queue** page; either starts and stops the drawing.

- **The switch is off by default.** Start it until all is drawn, or for a set
  time. It turns itself off when the queue is empty or the time is up, so
  prompts added later never load the graphics card on their own.
- **Stop works at once.** The picture being drawn is dropped and goes back into
  the queue; the card is free within seconds.
- **It gives way.** Before each prompt the worker looks for another Krea run,
  for 8.5 GB of free video memory and for load, and waits if something is in
  the way. After someone else's run it waits until Krea was quiet for two
  minutes, so it does not step between the pictures of a series. The page says
  what it waits for. It does not notice a game started while it draws: that
  picture is finished first, or press Stop.
- **The page shows** what is being drawn with each picture's step, then the
  queue in drawing order: place, about how long until it is its turn, prompt,
  settings and the folder it goes to. Click a prompt for its full text, its
  file names and what Krea said about each picture; click a batch to see only
  that one, cancelled prompts included. Places count over all projects, since
  there is one graphics card.
- Three failures in a row stop the queue. *Retry* puts failed and cancelled
  prompts back.
- Agents cancel only what they added themselves; the page can cancel anything.
- A batch with finished pictures is named at the top of the project's briefing,
  with its folder, for as many days as the briefing looks back.

- A prompt can start from a picture (`init_image`, `strength`) and keep a part of
  it (`mask_image`: Krea draws where it is white).

Mímir only keeps the list. The drawing is done by a worker on the PC (Windows,
where the generator is), which asks Mímir for work every 15 seconds:

```powershell
.venv\Scripts\mimir.exe krea-worker
```

It needs a write token of its own from **Clients & tokens**, not limited to
projects, in `~/LocalAI/krea2/queue/worker.json`:

```json
{ "url": "https://<machine>.<tailnet>.ts.net", "token": "mm_…" }
```

`KREA` names the generator's folder if it is not `~/LocalAI/krea2`. Pictures go
to `queue/<project>/<batch>/<name>_<job>_<nn>.png` in there and nowhere else: a
prompt cannot name a place to write to, so an agent copies what it wants into
its repository. Logs are beside them, in `queue/worker.log` and `queue/logs`.
While it draws, the PC does not fall asleep.

**Open folder** on the page opens the pictures' folder in Explorer, for the
project shown or for one batch. A browser cannot do that itself, so the worker
registers `mimir-krea:` links for your Windows user each time it starts. The
button works only in a browser on that PC, and the browser asks before the
first time. Such a link can open the queue's folders and nothing else.

To have it ready after every sign-in, put a shortcut to
`.venv\Scripts\pythonw.exe -m mimir.krea_worker` into the Startup folder
(`shell:startup`).

## Backups

The `backup` service writes one `pg_dump` a day into `./backups` on the host
(`BACKUP_DIR`), from 03:00 (`BACKUP_HOUR`, in `TZ`), and keeps 14 days
(`BACKUP_KEEP_DAYS`). If the PC was off at that hour, the dump runs when it
is next on. Each dump is checked with `pg_restore --list` before it gets its
dated name, so a failed one never replaces a good one. Put `BACKUP_DIR` on
another disk or a synced folder if you can: a backup on the same disk as the
database survives a broken Docker volume, not a dead disk.

Take one now:

```bash
docker compose run --rm backup now
```

Restore one (this replaces the current data):

```bash
docker compose stop mimir
docker compose exec -T db pg_restore -U hivemind -d hivemind --clean --if-exists --no-owner < backups/mimir-YYYYMMDD-HHMMSS.dump
docker compose start mimir
```

Embeddings are in the dump too; if the restore crosses a change of
`EMBED_MODEL` or `EMBED_DIMS`, the worker re-embeds on start.

## Commits

Mímir keeps no copy of any repository and holds no repository credential.
A project is a name: it can span several repositories, share one with other
projects, or have none. Commits reach the server because a client reports
them.

The usual client is a `pre-push` hook, plain `sh` with git and curl (Git for
Windows has both). Install it once per clone, from Git Bash or a Unix shell:

```bash
curl -fsSL https://<machine>.<tailnet>.ts.net/hooks/pre-push -o .git/hooks/pre-push
chmod +x .git/hooks/pre-push
git config mimir.url https://<machine>.<tailnet>.ts.net
git config mimir.project <slug>
git config mimir.token mm_…        # a write token for this machine, or export MIMIR_TOKEN
```

On every push it sends the pushed commits with their changed files to
`POST /api/commits`. It never blocks a push: if the server cannot be reached
it prints one line and the push goes on. Older history can be sent once with
`MIMIR_RANGE=main~100..main .git/hooks/pre-push`. If the repository sets
`core.hooksPath` (Husky and similar), put the hook there instead.

Only pushed commits count: local ones may still be amended or rebased.

What happens to a reported commit, strongest rule first:

1. **Explicit**: `record_change(commits=[…])` or **Link** in the web UI. Short
   SHAs are fine; they become the full SHA once the commit is reported.
2. **Tag**: `mm:<short id>` in the message links that entry.
3. **Path trigger**: a commit touching a file that an open reminder or
   requirement watches links to it and puts it at the top of the next
   briefing, with the commit and the file. Any edit or status change clears
   that. A commit that tags the entry does not trigger it.
4. **Suggestion**: a change entry with paths and no commits is offered the
   unclaimed commits from two hours around it whose files match. Nothing is
   linked without a click.

Reporting the same push twice changes nothing.

What it misses: commits that never pass through a hook, such as merges in the
GitHub web UI or commits made in CI. Path reminders still reach agents through
their briefings.

## Web UI

Sign in at `/login` with an admin-scoped token, or let Tailscale sign you in:
put your Tailscale login in `TAILSCALE_LOGINS` in `.env` and restart. Then,
on any of your devices on the tailnet, the UI opens without a token.

How the Tailscale sign-in works and what it trusts:

- `tailscale serve` adds a `Tailscale-User-Login` header to every request
  from a person on the tailnet, and drops any copy the browser sent. Devices
  with a tag carry no person, so they get no header.
- Mímir believes the header only for allow-listed logins, and only on requests
  addressed to the `PUBLIC_URL` name that arrive from a proxy address
  (`TAILSCALE_PROXY_IPS`). The app port listens on 127.0.0.1 only, so the only
  thing that can reach it from outside the Pi is `serve`.
- Each login signs in as its own admin client, `tailscale:<login>`, made on
  first sign-in. Your edits carry that name. Revoke it on Clients & tokens to
  lock that login out.
- The session cookie is tied to the login. A request without that login's
  header ends the session.
- Sign-in happens on page loads only, never on a form post, so the
  `SameSite=strict` cookie still guards against cross-site posts.
- *Sign out* keeps you out until you choose *Continue as …* on the sign-in
  page.

Agents still use tokens: they have no Tailscale login of their own.

The screens:

| Screen | What it does |
|---|---|
| Overview | Open requirements, due and triggered work, active decisions, recent changes, a per-project table, and a quick-add form |
| Entries | Filter by kind, state, tag and path (a file path or glob); sort by update, creation, priority or due date; hybrid search |
| Entry detail | Edit with preview, status, links by short id, commits and suggested commits; click a history row for its diff and *Restore* |
| Commits | Pushed commits per project, and suggested links to approve or dismiss |
| Krea queue | Start and stop, what is being drawn and how far each picture is, the queue in order with prompts and folders, finished pictures, batches, add, cancel and retry prompts |
| Clients & tokens | Create (shown once), scopes, default project, revoke, last use |
| Project settings | Name and description, commit hook setup, agent snippet, search status, retention, trash |

htmx (2.0.11) is served from `/static`, so the UI loads nothing from third
parties and works offline. To upgrade it, replace
`src/mimir/web/static/htmx.min.js` with the new release's `dist/htmx.min.js`.

Restoring a version makes its title, body and status current again as a new
version, so nothing is lost; the history stores only those three fields, so
priority, tags and paths stay as they are.

Deleting is web-only and soft: a deleted entry is gone everywhere for 30 days,
can be undone right away or restored from the project's trash, and is then
removed for good with its links and history.

Every six hours the server archives changes older than `ARCHIVE_AFTER_DAYS`
(180) unless they link to something still open, and closed requirements,
reminders and decisions untouched that long. Archived entries leave briefings
and default search; `ask` still finds them, and *Entries › Archived* restores
them for another period.

## The briefing

`get_briefing(project, paths?, task?, since_days = 7)` returns plain text in
this order, within 8,000 characters:

1. **Triggered by a commit**: open work a commit touched (set from milestone 4)
2. **Rules**: active decisions, the project's and its group's global ones, high priority first
3. **Open requirements**: by priority, then due date
4. **Due reminders**: no due date, overdue, due within 3 days, or snooze ended
5. **Matching your paths**: entries whose globs match a path you passed, history included
6. **Recent changes**: from the last `since_days` days
7. **Related to your task**: the top 5 search hits for `task` not listed above

Every part first gets a few titles, then the rest of its titles, then bodies
(cut to 300 characters) while the budget lasts. A long list of rules cannot
crowd out due reminders, and a part that overflows says how many more it has.

**Guides** come first and whole, on top of the 8,000 characters. A guide is a
decision tagged `guide`; its other tags are the words that call for it. The
global one for Krea is tagged `guide, krea, picture, pictures, image, images`,
so any task naming one of these gets the complete how-to. To change what
agents are told, edit that entry; no deployment is needed.

Paths are matched with gitignore-style globs. Pass repo-relative paths;
absolute ones are matched by their trailing parts. The same briefing is the
MCP resource `mimir://projects/{slug}/briefing`.

A reminder can only be snoozed with a `snoozed_until` in the future, and it
returns to the briefing when that time passes.

## Tools

| Tool | Does |
|---|---|
| `get_briefing` | Everything relevant before a task (above) |
| `ask` | Answers a question in one call: the best entries in full, their links and commits, or `found: false` |
| `search` | Hybrid search with filters (project, kinds, status, tags, paths, since) |
| `get_entry` | Full entry with links, commits and the last 5 versions; takes the 8-character short id |
| `list_projects` | Projects this client may access, with open-item counts |
| `create_project` | Adds a missing project (in `private`), or returns the existing one; not for tokens limited to certain projects |
| `recent_commits` | Reported commits with files and linked entries; `unlinked_only` finds SHAs for `record_change` |
| `record_change` | A change you made, with paths, commits and the requirements it implements |
| `add_requirement`, `add_reminder`, `record_decision` | One tool per kind, so each says when to use it |
| `update_entry` | Edit your own entry; needs the version you read (`version_conflict` otherwise) |
| `set_status` | Status and an optional note, on any entry |
| `krea_add`, `krea_queue`, `krea_switch`, `krea_cancel` | The Krea queue (above): add prompts, look, start or stop, take your own out again |
| `link_entries` | `implements`, `relates_to`, `blocks`, `supersedes` |

Errors come back as JSON with a code: `not_found`, `forbidden`,
`version_conflict`, `invalid_status`, `invalid_argument`.

## Search

Every search runs a keyword query and a vector query under the same filters
and merges the two top-50 lists by reciprocal rank fusion (k = 60). Keywords
catch class names and ticket IDs; vectors catch the same idea in other words
or in German. `match` says what the keyword side found (`all` words, a
`substring`, or nothing, so only `vector` hits remain).

A background worker embeds each entry's title, tags and body, and re-embeds
when they change or the model does. Writes never wait for it. When the model
is down, search is keyword only, says `semantic: false` with the reason, and
then also accepts entries that match any meaningful word of the query. That
step ignores short and common English and German words.

`EMBED_PROVIDER` picks the backend: `ollama` (default), `openai_compatible`
(`EMBED_BASE_URL`, `EMBED_API_KEY`), `sentence_transformers` (in-process;
`uv sync --extra local`), or `none`. Changing `EMBED_DIMS` rebuilds the
embeddings table and re-embeds at the next start.

## ask

`ask(question, project?, kinds?, max_entries = 5, hops = 1)` gives an agent
what it needs to answer, and the agent writes the answer. It returns the top
hits in full, the entries linked to them (`hops` steps, at most 2), the
current decision at the end of any supersedes chain, and every entry's
commits. Superseded and rejected entries carry a `warning`. The answer fits in
12,000 characters, and linked entries are cut before hits.

A hit must pass a minimum score: a keyword match on every word, or cosine
similarity of at least `EMBED_MIN_SIMILARITY` (0.5). When nothing passes, the
archive is searched too, and if still nothing passes, `found` is false and no
entries come back, so the agent says it does not know. The threshold is a
first guess; tune it once the real model runs.

## Develop

```bash
uv sync
uv run pytest            # needs Docker: starts its own pgvector container
uv run mimir serve    # reads .env; DATABASE_URL defaults to the db container
```

The suite starts a throwaway `pgvector/pgvector:pg17` container and stops it
afterwards; set `TEST_DATABASE_URL` to use a server you already run (it gets a
fresh `mimir_test` database). The tests run against that real Postgres: the service rules, the MCP tools over
HTTP with real tokens, and the web UI's sign-in and guards. No model runs in
them: a small fake embedder maps a few English and German words onto shared
dimensions, and the three providers are tested against mocked HTTP. They do not run
JavaScript, so a change to the UI's behaviour still needs a look in a browser.

Layout: `service/` is plain Python with no MCP or HTTP types and holds every
rule; `mcp_server.py` and `web/` are thin layers over it.

## Known gaps

- The schema has project groups, but there is one, `private`, and the UI has
  no group management. Nothing needs more: work projects stay out.
- The UI design mock is `design/ui-mock.html`.
- Deleting entries happens from the entry's detail pane, while the trash
  lives in Project settings (a project's) and on the Overview (global entries,
  and every project's on the all-projects view); the spec puts deleting in
  settings too.
- Semantic search has not yet run against the real Qwen3 model. The two
  similarity thresholds (`EMBED_MIN_SIMILARITY`, `EMBED_SEARCH_FLOOR`) are
  guesses until it has.
- The spec lists the `pgvector` Python package; vectors are passed as text
  literals instead, which needs no codec registration with asyncpg.
