"""The web UI: Jinja2 templates and HTMX, no JavaScript build step.

Every route calls the same service layer as the MCP tools. People sign in
once with an admin-scoped token, which sets a signed HttpOnly session cookie
for 7 days; the cookie holds only the client id, re-checked on every request
so a revoked token ends its sessions.

With TAILSCALE_LOGINS set, people on the tailnet need no token: the login
`tailscale serve` vouches for signs them in as its own admin client
(`tailscale:<login>`, made on first sign-in; revoke it to lock them out).
"""

from __future__ import annotations

import difflib
import json
from datetime import datetime, timezone
from ipaddress import ip_address
from itertools import groupby
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from markdown_it import MarkdownIt
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates
from sqlalchemy import text

from .. import db, embeddings
from ..config import Settings
from ..service import Caller, MimirError, admin, commits, entries, krea, retention
from ..service.model import KINDS, STATUSES
from ..snippet import agent_snippet, hook_setup

HERE = Path(__file__).parent
MAX_REPORT_BYTES = 8 * 1024 * 1024
SESSION_DAYS = 7

_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")


def _markdown(s: str) -> Markup:
    # html=False: raw HTML in a body is shown as text, never rendered.
    return Markup(_md.render(s or ""))


def _ago(iso: str | None) -> str:
    if not iso:
        return ""
    s = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    if s < 0:
        s = -s
        for n, u in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
            if s >= n:
                return f"in {int(s // n)}{u}"
        return "now"
    for n, u in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
        if s >= n:
            return f"{int(s // n)}{u}"
    return "now"


def _hue(slug: str) -> str:
    """A stable colour per project, so it reads the same on every screen."""
    h = sum((i + 1) * ord(c) for i, c in enumerate(slug or "")) * 47 % 360
    return f"hsl({h} 70% 65%)"


def _semantic_status() -> dict:
    """The rail's search line: is meaning-based search on, and if not, why."""
    sem = embeddings.current()
    if sem is None:
        return {"state": "off", "label": "Keyword search only",
                "title": "EMBED_PROVIDER=none: no embedding model is configured"}
    if sem.state == "ok":
        return {"state": "ok", "label": "Semantic search on", "title": f"{sem.model} via {sem.cfg.provider}, {sem.dims} dimensions"}
    if sem.state == "starting":
        return {"state": "starting", "label": "Semantic search starting", "title": f"Waiting for {sem.model}"}
    return {"state": "down", "label": "Keyword search only", "title": f"{sem.model}: {sem.error}"}


def _date(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%d %b %Y, %H:%M UTC") if iso else ""


_PRIO = {"high": 0, "normal": 1, "low": 2}
# The list's sort options. Applied to the (at most 200) hits, after search.
SORTS = {
    "updated": lambda e: e["updated_at"] or "",
    "created": lambda e: e["created_at"] or "",
    "priority": lambda e: (_PRIO.get(e["priority"], 1), e["due_at"] or "9999"),
    "due": lambda e: (e["due_at"] is None, e["due_at"] or ""),
}
_DESC = {"updated", "created"}


def _line_diff(a: str, b: str, context: int = 2) -> list[tuple[str, str]]:
    """Line diff of two bodies as (op, line) rows, unchanged runs folded."""
    rows: list[tuple[str, str]] = []
    sm = difflib.SequenceMatcher(None, (a or "").splitlines(), (b or "").splitlines(), autojunk=False)
    for group in sm.get_grouped_opcodes(context):
        if rows:
            rows.append(("gap", ""))
        for op, i1, i2, j1, j2 in group:
            if op == "equal":
                rows += [("eq", ln) for ln in sm.a[i1:i2]]
            else:
                rows += [("del", ln) for ln in sm.a[i1:i2]]
                rows += [("add", ln) for ln in sm.b[j1:j2]]
    return rows


# "Open" in the UI: anything still in play. Changes are always "recorded".
OPEN = ["recorded", "open", "in_progress", "snoozed", "active"]
CLOSED = ["done", "rejected", "superseded"]


class HostGuard:
    """Rejects requests whose Host is not ours (DNS rebinding) and unsafe
    requests whose Origin is someone else's (CSRF, on top of SameSite)."""

    def __init__(self, app, allowed_hosts: list[str]):
        self.app = app
        self.allowed = set(allowed_hosts)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            host = (urlsplit("//" + headers.get("host", "")).hostname or "").lower()
            if host not in self.allowed:
                return await PlainTextResponse("forbidden host", 403)(scope, receive, send)
            if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                origin = headers.get("origin")
                if origin and (urlsplit(origin).hostname or "").lower() not in self.allowed:
                    return await PlainTextResponse("forbidden origin", 403)(scope, receive, send)
        await self.app(scope, receive, send)


def build_web(settings: Settings, allowed_hosts: list[str]) -> Starlette:
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters.update(markdown=_markdown, ago=_ago, date=_date, hue=_hue)
    env.globals.update(KINDS=KINDS, STATUSES=STATUSES, public_url=settings.public_url,
                       semantic_status=_semantic_status)

    loopback_public = settings.public_host in ("localhost", "127.0.0.1", "::1")

    def tailscale_login(request: Request) -> str | None:
        """The allow-listed login `tailscale serve` vouches for, or None.

        Serve sets Tailscale-User-Login for people on the tailnet and drops
        any copy the client sent. It is believed only for requests that came
        through serve: addressed to the tailnet name and arriving from a
        proxy address (the app's port listens on 127.0.0.1 only)."""
        if not settings.tailscale_logins or loopback_public:
            return None
        host = (urlsplit("//" + request.headers.get("host", "")).hostname or "").lower()
        if host != settings.public_host:
            return None
        try:
            peer = ip_address(request.client.host if request.client else "")
        except ValueError:
            return None
        if not any(peer in net for net in settings.tailscale_proxies):
            return None
        login = request.headers.get("tailscale-user-login", "").strip().lower()
        return login if login in settings.tailscale_logins else None

    async def tailscale_sign_in(request: Request, login: str) -> str | None:
        async with db.engine().begin() as conn:
            cid = await admin.tailscale_client(conn, login)
        if cid is None:
            return None
        request.session.clear()
        # "ts" binds the session to the login: if a request arrives without
        # it (another device, the cookie copied elsewhere), the session ends.
        request.session.update(cid=str(cid), ts=login)
        return str(cid)

    async def current(request: Request) -> Caller | None:
        ts = tailscale_login(request)
        if request.session.get("ts") and request.session["ts"] != ts:
            request.session.clear()
        cid = request.session.get("cid")
        # Signing in on GET only: an unsafe request with no session cookie
        # (SameSite=strict withholds it cross-site) must not act as anyone.
        # After "Sign out", ts_off keeps the person out until they choose
        # "Continue as" on the sign-in page.
        if not cid and ts and not request.session.get("ts_off") and request.method in ("GET", "HEAD"):
            cid = await tailscale_sign_in(request, ts)
        if not cid:
            return None
        async with db.engine().connect() as conn:
            caller = await admin.caller_for_client(conn, cid)
        if caller is None or not caller.is_admin:
            request.session.clear()
            return None
        return caller

    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"

    def to_login(request: Request) -> Response:
        if is_htmx(request):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", 303)

    async def page_context(conn, caller: Caller, request: Request) -> dict:
        q = request.query_params
        return {
            "request": request,
            "caller": caller,
            "projects": await entries.list_projects(conn, caller),
            "project": q.get("project", ""),
        }

    # ---- auth ------------------------------------------------------------

    async def login(request: Request):
        error = None
        ts = tailscale_login(request)
        if request.method == "POST" and (await request.form()).get("via") == "tailscale":
            if ts is None:
                error = "Tailscale did not identify you as a login allowed in TAILSCALE_LOGINS."
            elif await tailscale_sign_in(request, ts):
                return RedirectResponse("/", 303)
            else:
                error = f"The client for {ts} has been revoked on Clients & tokens."
        elif request.method == "POST":
            form = await request.form()
            token = str(form.get("token", "")).strip()
            async with db.engine().begin() as conn:
                row = await admin.client_by_token(conn, token)
            if row is None:
                error = "That token is not valid, or it has been revoked."
            elif "admin" not in row["scopes"]:
                error = "The web UI needs a token with the admin scope."
            else:
                request.session.clear()
                request.session["cid"] = str(row["id"])
                return RedirectResponse("/", 303)
        return templates.TemplateResponse(request, "login.html", {"error": error, "ts_login": ts},
                                          status_code=401 if error else 200)

    async def logout(request: Request):
        request.session.clear()
        if settings.tailscale_logins:
            request.session["ts_off"] = True
        return RedirectResponse("/login", 303)

    # ---- entries ---------------------------------------------------------

    def filters(request: Request) -> dict:
        q = request.query_params
        return {
            "project": q.get("project", ""),
            "kind": q.get("kind", "") if q.get("kind", "") in KINDS else "",
            "state": q.get("state", "open") if q.get("state") in ("open", "closed", "all", "archived") else "open",
            "q": q.get("q", "").strip(),
            "tag": q.get("tag", "").strip(),
            "path": q.get("path", "").strip(),
            "sort": q.get("sort", "") if q.get("sort") in SORTS else "",
        }

    def query_string(f: dict, **over) -> str:
        merged = {**f, **over}
        return urlencode({k: v for k, v in merged.items() if v and not (k == "state" and v == "open")})

    async def entry_list(conn, caller: Caller, f: dict) -> dict:
        project = f["project"] if f["project"] not in ("", "global") else None
        global_only = f["project"] == "global"
        grouped = not (f["q"] or f["kind"] or f["tag"] or f["path"] or f["sort"]) and f["state"] == "open"
        if grouped:
            return {"sections": await entries.board(conn, caller, project=project, global_only=global_only)}
        status = {"open": OPEN, "closed": CLOSED, "all": None, "archived": None}[f["state"]]
        res = await entries.search(
            conn, caller, f["q"], project=project, global_only=global_only,
            kinds=[f["kind"]] if f["kind"] else None, status=status,
            tags=[f["tag"]] if f["tag"] else None, paths=[f["path"]] if f["path"] else None,
            archived_only=f["state"] == "archived", limit=200,
        )
        hits = res["hits"]
        if f["sort"]:
            hits = sorted(hits, key=SORTS[f["sort"]], reverse=f["sort"] in _DESC)
        return {"hits": hits, "total": res["total"], "match": res["match"]}

    async def entries_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        f = filters(request)
        selected = request.path_params.get("id") or request.query_params.get("e")
        async with db.engine().connect() as conn:
            try:
                ctx = await page_context(conn, caller, request)
                ctx.update(f=f, qs=lambda **o: query_string(f, **o), tab_counts=await entries.counts(
                    conn, caller, f["project"] or None))
                if f["project"] not in ("", "global"):
                    ctx["snippet"] = agent_snippet(f["project"])
                    ctx["hook_setup"] = hook_setup(settings.public_url, f["project"])
                ctx.update(await entry_list(conn, caller, f))
                ctx["entry"] = await entries.get_entry(conn, caller, selected, history=20) if selected else None
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "entries.html", ctx)

    async def entry_detail(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        if not is_htmx(request):
            return await entries_page(request)
        async with db.engine().connect() as conn:
            try:
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller})

    async def entry_new(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            projects = await entries.list_projects(conn, caller)
        kind = request.query_params.get("kind") or "decision"
        return templates.TemplateResponse(request, "_editor.html", {
            "entry": None, "projects": projects, "kind": kind if kind in KINDS else "decision",
            "project": request.query_params.get("project", ""), "error": None,
        })

    async def entry_edit(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            entry = await entries.get_entry(conn, caller, request.path_params["id"])
            projects = await entries.list_projects(conn, caller)
        return templates.TemplateResponse(request, "_editor.html", {
            "entry": entry, "projects": projects, "kind": entry["kind"], "error": None})

    def _form_fields(form) -> dict:
        return {
            "title": str(form.get("title", "")),
            "body": str(form.get("body", "")),
            "priority": str(form.get("priority", "normal")),
            "tags": str(form.get("tags", "")),
            "paths": str(form.get("paths", "")),
            "due_at": str(form.get("due_at", "")) or None,
        }

    def _changed(entry_id: str) -> dict:
        # Tells the list to refresh itself after a write.
        return {"HX-Trigger": "entries-changed", "HX-Push-Url": f"/entries/{entry_id}"}

    async def entry_save(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        fields = _form_fields(form)
        entry_id = request.path_params.get("id")
        async with db.engine().begin() as conn:
            try:
                if entry_id:
                    fields["status"] = str(form.get("status")) or None
                    entry = await entries.update_entry(conn, caller, entry_id, int(form.get("version", 0)), **fields)
                else:
                    kind = str(form.get("kind", ""))
                    project = str(form.get("project", "")) or None
                    entry = await entries.create_entry(
                        conn, caller, kind, project=project, use_default_project=False, **fields)
            except MimirError as e:
                await conn.rollback()
                async with db.engine().connect() as c2:
                    projects = await entries.list_projects(c2, caller)
                draft = {**fields, "id": entry_id, "version": form.get("version"),
                         "kind": form.get("kind"), "status": form.get("status"),
                         "project": form.get("project")}
                if isinstance(e, entries.VersionConflict):
                    e.message += " — someone changed it while you were editing. Your text is kept below; the current version is " \
                                 f"v{e.data['current']['version']}."
                    draft["version"] = e.data["current"]["version"]
                return templates.TemplateResponse(request, "_editor.html", {
                    "entry": draft if entry_id else None, "draft": draft, "projects": projects,
                    "kind": draft["kind"] or (draft.get("kind")), "error": e.message,
                    "project": draft["project"] or ""}, status_code=200)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def entry_status(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        try:
            async with db.engine().begin() as conn:
                entry = await entries.set_status(conn, caller, request.path_params["id"],
                                                 str(form.get("status", "")), note=str(form.get("note", "")) or None,
                                                 snoozed_until=str(form.get("snoozed_until", "")) or None)
        except MimirError as e:
            # Re-render with the message: htmx drops 4xx responses silently,
            # so an error status here would look like a button that does nothing.
            async with db.engine().connect() as conn:
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            return templates.TemplateResponse(request, "_detail.html", {
                "entry": entry, "caller": caller, "status_error": e.message,
                "status_draft": {"status": form.get("status"), "note": form.get("note", "")}})
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def entry_delete(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        sid = request.path_params["id"]
        async with db.engine().begin() as conn:
            try:
                await entries.delete_entry(conn, caller, sid)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_deleted.html", {"sid": sid, "days": retention.TRASH_DAYS},
                                          headers={"HX-Trigger": "entries-changed", "HX-Push-Url": "/entries"})

    async def _detail(request: Request, caller: Caller, entry_id: str, *, changed: bool = True, **extra):
        async with db.engine().connect() as conn:
            entry = await entries.get_entry(conn, caller, entry_id, history=20)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller, **extra},
                                          headers=_changed(entry["short_id"]) if changed else None)

    async def entry_diff(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        version = int(request.path_params["version"])
        async with db.engine().connect() as conn:
            try:
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=1000)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        by_v = {h["version"]: h for h in entry["history"]}
        cur, prev = by_v.get(version), by_v.get(version - 1)
        if cur is None:
            return PlainTextResponse("no such version", 404)
        changes, rows = {}, []
        if prev is not None:
            for k in ("title", "status"):
                if prev[k] != cur[k]:
                    changes[k] = (prev[k], cur[k])
            if prev["body"] != cur["body"]:
                rows = _line_diff(prev["body"], cur["body"])
        return templates.TemplateResponse(request, "_diff.html", {
            "changes": changes, "rows": rows, "version": version, "current": entry["version"],
            "sid": entry["short_id"]})

    async def entry_restore_version(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                await entries.restore_version(conn, caller, request.path_params["id"], int(form.get("version", 0)))
            except (MimirError, ValueError) as e:
                return PlainTextResponse(getattr(e, "message", str(e)), getattr(e, "http_status", 400))
        return await _detail(request, caller, request.path_params["id"])

    async def entry_link(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        sid = request.path_params["id"]
        try:
            async with db.engine().begin() as conn:
                await entries.link_entries(conn, caller, sid, str(form.get("target", "")).strip(),
                                           str(form.get("relation", "relates_to")))
        except MimirError as e:
            # Shown in the pane: htmx drops 4xx responses silently.
            return await _detail(request, caller, sid, changed=False, link_error=e.message)
        return await _detail(request, caller, sid)

    async def entry_unarchive(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().begin() as conn:
            try:
                await retention.restore_archived(conn, caller, request.path_params["id"])
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return await _detail(request, caller, request.path_params["id"])

    async def trash_restore(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().begin() as conn:
            try:
                sid = await retention.restore_deleted(conn, caller, request.path_params["id"])
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        if is_htmx(request) and request.headers.get("hx-target") == "detail":
            return await _detail(request, caller, sid)
        back = request.query_params.get("back") or "/entries"
        return RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/entries", 303)

    # ---- clients and projects -------------------------------------------

    async def clients_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        new_token = error = None
        async with db.engine().begin() as conn:
            if request.method == "POST":
                form = await request.form()
                try:
                    _, new_token = await admin.create_client(
                        conn, caller, str(form.get("name", "")),
                        scopes=form.getlist("scopes") or ["read", "write"],
                        default_project=str(form.get("default_project", "")) or None)
                except MimirError as e:
                    error = e.message
            ctx = await page_context(conn, caller, request)
            ctx.update(clients=await admin.list_clients(conn, caller), new_token=new_token, error=error,
                       mcp_url=f"{settings.public_url}/mcp")
        return templates.TemplateResponse(request, "clients.html", ctx)

    async def client_revoke(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().begin() as conn:
            try:
                await admin.revoke_client(conn, caller, request.path_params["id"])
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return RedirectResponse("/clients", 303)

    async def project_create(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                p = await admin.create_project(conn, caller, str(form.get("slug", "")), str(form.get("name", "")),
                                               description=str(form.get("description", "")))
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return RedirectResponse(f"/entries?project={p['slug']}", 303)

    async def project_settings(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        slug = request.path_params["slug"]
        notice = error = None
        async with db.engine().begin() as conn:
            if request.method == "POST":
                form = await request.form()
                try:
                    await admin.update_project(conn, caller, slug, name=str(form.get("name", "")),
                                               description=str(form.get("description", "")))
                    notice = "Saved."
                except MimirError as e:
                    error = e.message
            ctx = await page_context(conn, caller, request)
            proj = next((p for p in ctx["projects"] if p["slug"] == slug), None)
            if proj is None:
                return PlainTextResponse(f"no project '{slug}'", 404)
            sem = embeddings.current()
            last = (await conn.execute(text("""
                SELECT count(*) AS n, max(reported_at) AS last, count(DISTINCT repo) AS repos
                  FROM commits c JOIN projects p ON p.id = c.project_id WHERE p.slug = :s
            """), {"s": slug})).mappings().first()
            ctx.update(
                active="settings", project=slug, proj=proj, notice=notice, error=error,
                snippet=agent_snippet(slug), hook_setup=hook_setup(settings.public_url, slug),
                commit_stats=dict(last), trash=await retention.trash(conn, caller, slug),
                pending=await embeddings.pending_count(conn, sem.model) if sem else None,
                archive_days=retention.archive_after_days(), trash_days=retention.TRASH_DAYS,
                embed=sem,
            )
        return templates.TemplateResponse(request, "settings.html", ctx)

    async def overview(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        project = request.query_params.get("project", "")
        async with db.engine().connect() as conn:
            ctx = await page_context(conn, caller, request)
            rows = await entries.summary(conn, caller)
            try:
                board = await entries.board(conn, caller, project=project if project not in ("", "global") else None,
                                            global_only=project == "global", per_section=8)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
            # A project's trash is on its settings page. Global entries have no
            # project, so theirs is here; the all-projects view shows every one.
            trash = await retention.trash(conn, caller, project or None) if project in ("", "global") else None
        if project:
            rows = [r for r in rows if (r["slug"] or "global") == project]
        keys = ("requirements", "requirements_high", "reminders", "overdue", "due_soon", "triggered",
                "decisions", "changes_week")
        totals = {k: sum(r[k] for r in rows) for k in keys}
        # The list rows (_macros.row) read f, entry and qs, as on the entries page.
        ctx.update(f={"project": project}, entry=None, qs=lambda **o: urlencode({"project": project} if project else {}))
        ctx.update(trash=trash, trash_days=retention.TRASH_DAYS,
                   back=f"/overview?{urlencode({'project': project})}" if project else "/overview")
        ctx.update(active="overview", rows=rows, totals=totals,
                   sections={s["key"]: s for s in board}, error=request.query_params.get("error"))
        return templates.TemplateResponse(request, "overview.html", ctx)

    async def quick_add(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        project = str(form.get("project", "")) or None
        async with db.engine().begin() as conn:
            try:
                e = await entries.create_entry(
                    conn, caller, str(form.get("kind", "")), project=project, use_default_project=False,
                    title=str(form.get("title", "")), body=str(form.get("body", "")),
                    priority=str(form.get("priority", "normal")), due_at=str(form.get("due_at", "")) or None)
            except MimirError as err:
                back = urlencode({"project": form.get("back_project", ""), "error": err.message})
                return RedirectResponse(f"/overview?{back}", 303)
        return RedirectResponse(f"/entries/{e['short_id']}?project={project or 'global'}", 303)

    async def commit_suggestion(request: Request):
        """Approve or dismiss a rule-4 suggestion from the Commits screen."""
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        entry_id, sha = str(form.get("entry", "")), str(form.get("sha", ""))
        async with db.engine().begin() as conn:
            try:
                if request.path_params["action"] == "link":
                    await commits.link_commit(conn, caller, entry_id, sha)
                else:
                    await commits.dismiss_suggestion(conn, caller, entry_id, sha)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return RedirectResponse(f"/commits?{urlencode({'project': form.get('project', '')})}", 303)

    async def entry_dismiss_commit(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                await commits.dismiss_suggestion(conn, caller, request.path_params["id"], str(form.get("sha", "")))
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return await _detail(request, caller, request.path_params["id"], changed=False)

    # ---- commits ---------------------------------------------------------

    async def api_commits(request: Request):
        """Where the pre-push hook reports. Bearer token, no session: the
        hook is a machine, and the web UI's cookie never reaches it."""
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if int(request.headers.get("content-length") or 0) > MAX_REPORT_BYTES:
            return JSONResponse({"error": "invalid_argument", "message": "report too large"}, 413)
        async with db.engine().begin() as conn:
            row = await admin.client_by_token(conn, token) if token else None
            if row is None:
                return JSONResponse({"error": "forbidden", "message": "no valid bearer token"}, 401)
            caller = await admin.caller_for_client(conn, row["id"])
            body = await request.body()
            if len(body) > MAX_REPORT_BYTES:
                return JSONResponse({"error": "invalid_argument", "message": "report too large"}, 413)
            h = request.headers
            try:
                if h.get("content-type", "").startswith("application/json"):
                    data = json.loads(body or b"{}")
                    items = data.get("commits") or []
                    project, repo, branch = data.get("project"), data.get("repo", ""), data.get("branch")
                else:
                    items = commits.parse_git_log(body.decode("utf-8", "replace"))
                    # X-Hivemind-*: hooks installed before the rename to Mímir.
                    project = (h.get("x-mimir-project") or h.get("x-hivemind-project")
                               or request.query_params.get("project"))
                    repo = h.get("x-mimir-repo") or h.get("x-hivemind-repo", "")
                    branch = h.get("x-mimir-branch") or h.get("x-hivemind-branch")
                result = await commits.report_commits(conn, caller, items, project=project or None,
                                                      repo=repo, branch=branch)
            except MimirError as e:
                return JSONResponse(e.to_dict(), e.http_status)
            except ValueError:
                return JSONResponse({"error": "invalid_argument", "message": "body is not valid JSON"}, 400)
        return JSONResponse(result)

    # ---- the Krea queue ----------------------------------------------------

    def krea_groups(jobs: list[dict]) -> list[dict]:
        """Neighbours of one batch under one heading: they share the folder,
        and a batch can be 200 prompts long. The order stays as it is."""
        out = []
        for (project, batch), some in groupby(jobs, key=lambda j: (j["project"], j["batch"])):
            some = [{**j, "pictures": krea.pictures(j)} for j in some]
            # A finished job's folder is where it lies, not where the next would go.
            out.append({"project": project, "batch": batch, "folder": some[0]["folder"], "jobs": some})
        return out

    async def krea_context(conn, caller: Caller, view: dict) -> dict:
        project, batch = view["project"], view["batch"]
        only = {"project": project or None, "batch": batch or None}
        waiting = await krea.jobs(conn, caller, **only, status=["queued"], limit=500 if view["all"] or batch else 50)
        finished = await krea.jobs(conn, caller, **only, status=["done", "failed"] + (["cancelled"] if batch else []),
                                   limit=500 if batch else 25)
        # Whatever is filtered: this is what everything else waits for.
        now = await krea.jobs(conn, caller, status=["running"], limit=1)
        return {**view, "q": await krea.state(conn, caller),
                "batches": await krea.batches(conn, caller, project=project or None),
                "now": [{**j, "pictures": krea.pictures(j)} for j in now],
                "waiting": krea_groups(waiting), "waiting_shown": len(waiting),
                "waiting_total": await krea.count(conn, caller, **only, status=["queued"]),
                "finished": krea_groups(finished)}

    def krea_view(project: str, batch: str = "", all_: str = "") -> dict:
        """What the page is narrowed to. A batch's name belongs to a project."""
        project = "" if project == "global" else project
        return {"project": project, "batch": batch if project else "", "all": bool(all_)}

    def krea_asked(request: Request) -> dict:
        q = request.query_params
        return krea_view(q.get("project", ""), q.get("batch", ""), q.get("all", ""))

    async def krea_page(request: Request, error: str | None = None, draft: dict | None = None, view: dict | None = None):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            try:
                ctx = await page_context(conn, caller, request)
                ctx.update(await krea_context(conn, caller, view or krea_asked(request)), error=error, draft=draft or {})
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "krea.html", ctx)

    async def krea_live(request: Request):
        """The part of the page that refreshes itself."""
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            try:
                ctx = await krea_context(conn, caller, krea_asked(request))
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_krea.html", ctx)

    async def krea_action(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        f = {k: str(v) for k, v in form.items()}
        back = krea_view(f.get("back", ""), f.get("back_batch", ""))
        action = request.path_params["action"]
        try:
            async with db.engine().begin() as conn:
                if action == "start":
                    await krea.start(conn, caller, f.get("minutes") or None)
                elif action == "stop":
                    await krea.stop(conn, caller)
                elif action in ("cancel", "retry"):
                    await getattr(krea, action)(conn, caller, ids=[f["id"]] if f.get("id") else None,
                                                project=f.get("project"), batch=f.get("batch"))
                elif action == "add":
                    width, _, height = f.get("size", "").partition("x")
                    await krea.add(conn, caller, f.get("project"), f.get("batch", ""),
                                   [{"prompt": p} for p in f.get("prompts", "").splitlines() if p.strip()],
                                   width=width, height=height, count=f.get("count", 1),
                                   pixel_lora="pixel_lora" in f, priority=f.get("priority", "normal"))
                else:
                    return PlainTextResponse("not found", 404)
        except MimirError as e:
            # Shown on the page, with what was typed still in the form.
            return await krea_page(request, e.message, f if action == "add" else None, back)
        where = urlencode({k: back[k] for k in ("project", "batch") if back[k]})
        return RedirectResponse(f"/krea?{where}" if where else "/krea", 303)

    async def api_krea(request: Request):
        """What the worker on the PC calls (mimir.krea_worker): next, beat,
        finish. Bearer token, no session, like the commit hook."""
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        try:
            data = json.loads(await request.body() or b"{}")
            async with db.engine().begin() as conn:
                caller = await admin.caller_by_token(conn, token)
                if caller is None:
                    return JSONResponse({"error": "forbidden", "message": "no valid bearer token"}, 401)
                call = request.path_params["call"]
                if call == "next":
                    out = await krea.next_job(conn, caller, data.get("host", ""), claim=bool(data.get("claim")),
                                              note=data.get("note", ""), out=data.get("out", ""))
                elif call == "beat":
                    out = await krea.beat(conn, caller, data["id"], data["attempt"], data.get("progress"))
                elif call == "finish":
                    out = await krea.finish(conn, caller, data["id"], data["attempt"], data["status"],
                                            files=data.get("files"), error=data.get("error"), seconds=data.get("seconds"),
                                            progress=data.get("progress"))
                else:
                    return JSONResponse({"error": "not_found", "message": "next, beat or finish"}, 404)
        except MimirError as e:
            return JSONResponse(e.to_dict(), e.http_status)
        except (KeyError, TypeError, ValueError, AttributeError):
            return JSONResponse({"error": "invalid_argument", "message": "bad request body"}, 400)
        return JSONResponse(out)

    async def hook_script(request: Request):
        # Served with LF endings whatever the checkout did to them: sh would
        # choke on a carriage return.
        script = (HERE.parent / "hooks" / "pre-push").read_text(encoding="utf-8").replace("\r\n", "\n")
        return PlainTextResponse(script, headers={"Content-Disposition": 'inline; filename="pre-push"'})

    async def commits_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        project = request.query_params.get("project", "")
        async with db.engine().connect() as conn:
            ctx = await page_context(conn, caller, request)
            if not project and ctx["projects"]:
                return RedirectResponse(f"/commits?project={ctx['projects'][0]['slug']}", 303)
            try:
                rows = await commits.recent_commits(
                    conn, caller, project, limit=100,
                    unlinked_only=request.query_params.get("unlinked") == "1") if project else []
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
            try:
                sugg = await commits.open_suggestions(conn, caller, project) if project else []
            except MimirError:
                sugg = []
        ctx.update(commits=rows, unlinked=request.query_params.get("unlinked") == "1", active="commits",
                   suggestions=sugg)
        return templates.TemplateResponse(request, "commits.html", ctx)

    async def entry_link_commit(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                await commits.link_commit(conn, caller, request.path_params["id"], str(form.get("sha", "")))
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            except MimirError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def preview(request: Request):
        if await current(request) is None:
            return Response(status_code=401)
        body = (await request.body()).decode("utf-8", "replace")[:200_000]
        return Response(str(_markdown(body)), media_type="text/html")

    async def home(request: Request):
        return RedirectResponse("/overview", 303)

    async def health(request: Request):
        return PlainTextResponse("ok")

    https = settings.public_url.startswith("https://")
    return Starlette(
        routes=[
            Route("/", home),
            Route("/healthz", health),
            Route("/login", login, methods=["GET", "POST"]),
            Route("/logout", logout, methods=["POST"]),
            Route("/entries", entries_page),
            Route("/entries", entry_save, methods=["POST"]),
            Route("/entries/new", entry_new),
            Route("/entries/{id}", entry_detail),
            Route("/entries/{id}", entry_save, methods=["POST"]),
            Route("/entries/{id}/edit", entry_edit),
            Route("/entries/{id}/status", entry_status, methods=["POST"]),
            Route("/entries/{id}/delete", entry_delete, methods=["POST"]),
            Route("/clients", clients_page, methods=["GET", "POST"]),
            Route("/clients/{id}/revoke", client_revoke, methods=["POST"]),
            Route("/projects", project_create, methods=["POST"]),
            Route("/preview", preview, methods=["POST"]),
            Route("/api/commits", api_commits, methods=["POST"]),
            Route("/api/krea/{call:str}", api_krea, methods=["POST"]),
            Route("/krea", krea_page),
            Route("/krea/live", krea_live),
            Route("/krea/{action:str}", krea_action, methods=["POST"]),
            Route("/hooks/pre-push", hook_script),
            Route("/commits", commits_page),
            Route("/entries/{id}/commits", entry_link_commit, methods=["POST"]),
            Route("/entries/{id}/commits/dismiss", entry_dismiss_commit, methods=["POST"]),
            Route("/entries/{id}/diff/{version:int}", entry_diff),
            Route("/entries/{id}/restore", entry_restore_version, methods=["POST"]),
            Route("/entries/{id}/links", entry_link, methods=["POST"]),
            Route("/entries/{id}/unarchive", entry_unarchive, methods=["POST"]),
            Route("/trash/{id}/restore", trash_restore, methods=["POST"]),
            Route("/overview", overview),
            Route("/overview/add", quick_add, methods=["POST"]),
            Route("/projects/{slug}/settings", project_settings, methods=["GET", "POST"]),
            Route("/commits/{action:str}", commit_suggestion, methods=["POST"]),
            Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
        ],
        middleware=[
            Middleware(HostGuard, allowed_hosts=allowed_hosts),
            Middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="mm_session",
                       max_age=SESSION_DAYS * 86400, same_site="strict", https_only=https),
        ],
    )
