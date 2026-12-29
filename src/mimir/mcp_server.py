"""The MCP side: tools agents use to read and write the shared memory.

The spec's 13 tools: get_briefing (also a resource), ask, search,
get_entry, list_projects, recent_commits, and the create, update, status and
link tools; plus create_project, so an agent in a new repository needs no
web UI first (decided 10 Dec 2026), and the four krea_* tools for the picture
queue. Commits arrive through the hook's
POST /api/commits, not MCP.

Tool descriptions cost context in every agent session, so each docstring says
when to use the tool and no more.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel, Field

from . import __version__, db
from .auth import MimirTokenVerifier
from .service import Caller, MimirError, admin, ask as ask_service, briefing, commits, entries, krea
from .snippet import INSTRUCTIONS

Project = Annotated[str | None, Field(description="Project slug: the repository's folder name in lower case.")]
Tags = Annotated[list[str] | None, Field(description="Short topic tags.")]
Paths = Annotated[list[str] | None, Field(description="Gitignore-style globs of the files this concerns, e.g. src/auth/**.")]
Priority = Literal["low", "normal", "high"]
Kind = Literal["change", "requirement", "reminder", "decision"]


class KreaPrompt(BaseModel):
    prompt: str = Field(description="What the picture shows. Krea ignores 'no ...': say what is there.")
    name: str = Field(default="", description="Start of the file name, e.g. the block it is for.")
    seed: int = 1
    init_image: str | None = Field(default=None, description="Absolute path on the PC of a picture to start from. It must still exist when the job runs: no scratchpad.")
    strength: float | None = Field(default=None, description="With init_image: 0 keeps it, 1 forgets it.")
    mask_image: str | None = Field(default=None, description="With init_image: absolute path of a picture of the same size. Krea draws where it is white and keeps the start picture where it is black.")


async def _caller() -> Caller:
    tok = get_access_token()
    if tok is None:
        raise ToolError(json.dumps({"error": "forbidden", "message": "no valid bearer token"}))
    async with db.engine().connect() as conn:
        caller = await admin.caller_for_client(conn, tok.client_id)
    if caller is None:
        raise ToolError(json.dumps({"error": "forbidden", "message": "this token has been revoked"}))
    return caller


async def _run(fn, *args, **kwargs):
    caller = await _caller()
    try:
        async with db.engine().begin() as conn:
            return await fn(conn, caller, *args, **kwargs)
    except MimirError as e:
        raise ToolError(json.dumps(e.to_dict(), default=str))


def build_mcp(public_url: str | None = None) -> FastMCP:
    mcp = FastMCP(
        "mimir",
        instructions=INSTRUCTIONS,
        version=__version__,
        auth=MimirTokenVerifier(base_url=public_url),
    )

    # ---- read ------------------------------------------------------------

    @mcp.tool
    async def get_briefing(
        project: Project = None,
        paths: Annotated[list[str] | None, Field(description="Repo-relative paths you plan to edit; entries watching them are included.")] = None,
        task: Annotated[str | None, Field(description="The task in a sentence; related entries are included.")] = None,
        since_days: Annotated[int, Field(ge=1, le=90, description="How far back recent changes go.")] = 7,
    ) -> str:
        """Call first, before any task: the project's rules, open requirements, due reminders, entries tied to your paths, recent changes and entries related to your task."""
        return await _run(briefing.get_briefing, project, paths=paths, task=task, since_days=since_days)

    @mcp.resource("mimir://projects/{slug}/briefing", mime_type="text/markdown")
    async def project_briefing(slug: str) -> str:
        """The project's briefing, for clients that load resources at startup."""
        return await _run(briefing.get_briefing, slug)

    @mcp.tool
    async def ask(
        question: Annotated[str, Field(description="The question, in plain words.")],
        project: Annotated[str | None, Field(description="Project slug; includes its group's global entries.")] = None,
        kinds: list[Kind] | None = None,
        max_entries: Annotated[int, Field(ge=1, le=20)] = 5,
        hops: Annotated[int, Field(ge=0, le=2, description="How many link steps to follow from each hit.")] = 1,
    ) -> dict:
        """Answer a question from the memory: the best-matching entries in full, their linked entries and commits. found: false means nothing recorded answers it; say so instead of guessing."""
        return await _run(ask_service.ask, question, project=project, kinds=kinds, max_entries=max_entries, hops=hops)

    @mcp.tool
    async def search(
        query: Annotated[str, Field(description="Plain words, names or IDs. Empty lists the newest entries.")] = "",
        project: Annotated[str | None, Field(description="Project slug; includes its group's global entries.")] = None,
        kinds: list[Kind] | None = None,
        status: Annotated[list[str] | None, Field(description="e.g. ['open', 'in_progress'].")] = None,
        tags: Annotated[list[str] | None, Field(description="Entries must carry all of these.")] = None,
        paths: Annotated[list[str] | None, Field(description="Only entries whose globs match one of these files.")] = None,
        since: Annotated[datetime | None, Field(description="Only entries updated since then.")] = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        include_archived: bool = False,
    ) -> dict:
        """Find entries by meaning and keywords. Returns ranked hits with a snippet; use get_entry for the full text."""
        return await _run(entries.search, query, project=project, kinds=kinds, status=status, tags=tags,
                          paths=paths, since=since, limit=limit, include_archived=include_archived)

    @mcp.tool
    async def get_entry(id: Annotated[str, Field(description="Entry id or its 8-character short id.")]) -> dict:
        """Full entry with its links, linked commits and the last 5 versions."""
        return await _run(entries.get_entry, id)

    @mcp.tool
    async def recent_commits(
        project: Project = None,
        since: Annotated[datetime | None, Field(description="Only commits made since then.")] = None,
        path: Annotated[str | None, Field(description="Only commits touching this path or glob.")] = None,
        unlinked_only: Annotated[bool, Field(description="Leave out commits a change entry already claims.")] = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
    ) -> list[dict]:
        """Pushed commits with their files and linked entries, newest first. Use unlinked_only to find the SHAs to pass to record_change."""
        return await _run(commits.recent_commits, project, since=since, path=path,
                          unlinked_only=unlinked_only, limit=limit)

    @mcp.tool
    async def list_projects() -> list[dict]:
        """Projects this client may access, with counts of open items."""
        return await _run(entries.list_projects)

    # ---- write -----------------------------------------------------------

    @mcp.tool
    async def create_project(
        slug: Annotated[str, Field(description="The repository's folder name in lower case: letters, digits, '-' and '_'.")],
        name: Annotated[str, Field(description="Display name; defaults to the slug.")] = "",
        description: str = "",
    ) -> dict:
        """Add the project for this repository if list_projects does not have it. Safe to call when it exists (created: false)."""
        return await _run(admin.ensure_project, slug, name=name, description=description)

    @mcp.tool
    async def record_change(
        title: Annotated[str, Field(description="One line: what changed.")],
        body: Annotated[str, Field(description="Markdown: why, and anything the next agent should know.")],
        project: Project = None,
        paths: Paths = None,
        commits: Annotated[list[str] | None, Field(description="SHAs of the commits, if pushed.")] = None,
        implements: Annotated[list[str] | None, Field(description="Ids of requirements this change implements.")] = None,
        tags: Tags = None,
    ) -> dict:
        """Record a code change you made, after you made it."""
        return await _run(entries.create_entry, "change", title=title, body=body, project=project,
                          paths=paths, commits=commits, implements=implements, tags=tags)

    @mcp.tool
    async def add_requirement(
        title: Annotated[str, Field(description="One line: what must be true.")],
        body: Annotated[str, Field(description="Markdown: details and acceptance criteria.")],
        project: Project = None,
        priority: Priority = "normal",
        due_at: datetime | None = None,
        paths: Paths = None,
        tags: Tags = None,
    ) -> dict:
        """Record something the project must do or satisfy. Starts as open."""
        return await _run(entries.create_entry, "requirement", title=title, body=body, project=project,
                          priority=priority, due_at=due_at, paths=paths, tags=tags)

    @mcp.tool
    async def add_reminder(
        title: Annotated[str, Field(description="One line: what must not be forgotten.")],
        body: str = "",
        project: Annotated[str | None, Field(description="Project slug. Omit for a global reminder.")] = None,
        due_at: datetime | None = None,
        paths: Annotated[list[str] | None, Field(description="Globs of files that should bring this up when touched.")] = None,
        priority: Priority = "normal",
    ) -> dict:
        """Leave a reminder or TODO for whoever works here next, e.g. 'migrate X before touching Y'."""
        return await _run(entries.create_entry, "reminder", title=title, body=body, project=project,
                          due_at=due_at, paths=paths, priority=priority, use_default_project=False)

    @mcp.tool
    async def record_decision(
        title: Annotated[str, Field(description="One line: the decision or rule.")],
        body: Annotated[str, Field(description="Markdown: the reasoning and what it rules out.")],
        project: Annotated[str | None, Field(description="Project slug. Omit for a global rule.")] = None,
        supersedes: Annotated[list[str] | None, Field(description="Ids of decisions this replaces; they become superseded.")] = None,
        paths: Paths = None,
        tags: Tags = None,
    ) -> dict:
        """Record a decision or ground rule that later work must follow."""
        return await _run(entries.create_entry, "decision", title=title, body=body, project=project,
                          supersedes=supersedes, paths=paths, tags=tags, use_default_project=False)

    @mcp.tool
    async def update_entry(
        id: str,
        version: Annotated[int, Field(description="The version you read. A stale one returns version_conflict with the current entry.")],
        title: str | None = None,
        body: str | None = None,
        status: str | None = None,
        priority: Priority | None = None,
        tags: list[str] | None = None,
        paths: list[str] | None = None,
        due_at: datetime | None = None,
    ) -> dict:
        """Edit an entry this client wrote. Omitted fields stay as they are."""
        fields = {k: v for k, v in dict(title=title, body=body, status=status, priority=priority,
                                        tags=tags, paths=paths, due_at=due_at).items() if v is not None}
        return await _run(entries.update_entry, id, version, **fields)

    @mcp.tool
    async def set_status(
        id: str,
        status: Annotated[str, Field(description=(
            "requirement: open, in_progress, done, rejected · reminder: open, snoozed, done · "
            "decision: active, superseded"))],
        note: Annotated[str | None, Field(description="Why; appended to the body with a timestamp.")] = None,
        snoozed_until: Annotated[datetime | None, Field(description="With status snoozed: when it comes back.")] = None,
    ) -> dict:
        """Change the status of any entry, yours or another client's, optionally with a note."""
        return await _run(entries.set_status, id, status, note=note, snoozed_until=snoozed_until)

    @mcp.tool
    async def link_entries(
        from_id: str,
        to_id: str,
        relation: Literal["implements", "relates_to", "blocks", "supersedes"],
    ) -> dict:
        """Link two entries, e.g. a change that implements a requirement."""
        return await _run(entries.link_entries, from_id, to_id, relation)

    # ---- the Krea queue ----------------------------------------------------

    @mcp.tool
    async def krea_add(
        batch: Annotated[str, Field(description="Short name for these prompts, e.g. 'block textures'.")],
        prompts: Annotated[list[KreaPrompt], Field(description="At most 200 per call.")],
        project: Project = None,
        width: Annotated[int, Field(description="Multiple of 64.")] = 1024,
        height: Annotated[int, Field(description="Multiple of 64.")] = 1024,
        count: Annotated[int, Field(ge=1, le=8, description="Pictures per prompt, with following seeds.")] = 1,
        pixel_lora: Annotated[bool, Field(description="Use the 16x16 pixel art icon model.")] = False,
        priority: Annotated[Priority, Field(description="high is drawn before everything else.")] = "normal",
    ) -> dict:
        """Queue prompts for Krea, the picture generator on the owner's PC. They are drawn once the queue is started and the graphics card is free, about 35 s a picture; the pictures land in a folder on that PC, named in the answer. How to prompt it, or draw without the queue: get_briefing with a task that names Krea."""
        return await _run(krea.add, project, batch, [p.model_dump() for p in prompts], width=width, height=height,
                          count=count, pixel_lora=pixel_lora, priority=priority)

    @mcp.tool
    async def krea_queue(
        project: Project = None,
        batch: str | None = None,
        status: list[Literal["queued", "running", "done", "failed", "cancelled"]] | None = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 20,
    ) -> dict:
        """The Krea queue: is it running, how much is left, the batches with their folders, and jobs in drawing order: place in the queue, minutes of drawing before it, prompt, folder, how far each picture is, files or errors."""
        return await _run(krea.overview, project=project, batch=batch, status=status, limit=limit)

    @mcp.tool
    async def krea_switch(
        action: Literal["start", "stop"],
        minutes: Annotated[int | None, Field(ge=1, le=1440, description="With start: stop by itself after this long.")] = None,
    ) -> dict:
        """Start or stop drawing the Krea queue. It loads the owner's graphics card: start it only when the owner said so. Stop takes effect within seconds and loses nothing. It stops by itself when the queue is empty."""
        if action == "start":
            return await _run(krea.start, minutes)
        return await _run(krea.stop)

    @mcp.tool
    async def krea_cancel(
        ids: Annotated[list[str] | None, Field(description="Job ids or short ids.")] = None,
        project: Project = None,
        batch: Annotated[str | None, Field(description="With project: every job of this batch that is not drawn yet.")] = None,
    ) -> dict:
        """Take jobs you added out of the Krea queue."""
        return await _run(krea.cancel, ids=ids, project=project, batch=batch)

    return mcp
