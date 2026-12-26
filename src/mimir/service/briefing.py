"""get_briefing: everything an agent needs before it starts, in one call.

An MCP server cannot push into a running agent or watch its edits, so every
reminder reaches the agent when the agent asks: at session start, before it
edits files, or in the next briefing after a commit touched a watched path.

The answer is built in the spec's order, with triggered entries above all:

    -. Guides      how-to decisions the task calls for, whole (see GUIDE_TAG)
    0. Triggered   open reminders/requirements a reported commit touched, with the commit and file
    1. Rules       active decisions of the project and its group's global ones
    2. Requirements  open and in progress, by priority, then due date
    3. Due reminders  no due date, due already, due within 3 days, or snooze ended
    4. Path matches   entries whose globs match a path the agent passed
    5. Recent changes  changes from the last `since_days` days
    6. Task matches   top 5 search hits for `task` not listed above

It is plain text on purpose: it goes straight into an agent's context, and
the budget (8,000 characters by default) is counted in characters. Guides
come on top of it: cut short, they would send the agent looking by hand.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pathspec
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .entries import COLS, FROM, PRIORITY_ORDER, _default_project, _visibility, attention_flags, \
    resolve_project, search, short_id
from .commits import trigger_details
from .krea import briefing_lines
from .errors import InvalidArgument
from .model import Caller

DEFAULT_BUDGET = 8000
BODY_CHARS = 300
TASK_MATCHES = 5
PATH_MATCHES = 15
# A decision with this tag is a how-to. Its other tags are the words that call
# for it: a task that names one gets the whole text, not the first 300 characters.
GUIDE_TAG = "guide"
GUIDE_CHARS = 8000        # all guides of one briefing together
_DRIVE = re.compile(r"^[A-Za-z]:/")


@dataclass
class Item:
    row: dict
    meta: list[str] = field(default_factory=list)
    note: str = ""            # e.g. which path matched
    seen_above: bool = False  # already listed in an earlier part
    full: bool = False        # render with body excerpt

    @property
    def id(self):
        return self.row["id"]

    def line(self) -> str:
        meta = " · ".join(m for m in self.meta if m)
        s = f"- [{short_id(self.row['id'])}] {self.row['title']}" + (f" · {meta}" if meta else "")
        if self.note:
            s += f" · {self.note}"
        if self.seen_above:
            s += " (listed above)"
        return s

    def render(self) -> str:
        if not self.full:
            return self.line()
        body = re.sub(r"\s+", " ", self.row["body"] or "").strip()
        if not body:
            return self.line()
        if len(body) > BODY_CHARS:
            body = body[:BODY_CHARS].rstrip() + "…"
        return self.line() + "\n  " + body


@dataclass
class Part:
    title: str
    items: list[Item]
    shown: int = 0            # how many items fit

    def render(self) -> str:
        if not self.items:
            return ""
        out = [f"## {self.title} ({len(self.items)})"]
        out += [i.render() for i in self.items[: self.shown]]
        more = len(self.items) - self.shown
        if more:
            out.append(f"- …and {more} more (search or get_entry for the rest)")
        return "\n".join(out)


def path_candidates(path: str) -> list[str]:
    """Agents pass repo-relative paths, but some pass absolute ones. For an
    absolute path try every suffix, so `C:/code/shop/src/a.py` still meets
    a glob written as `src/**`."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if p.startswith("/") or _DRIVE.match(p):
        parts = [x for x in _DRIVE.sub("", p).split("/") if x]
        return ["/".join(parts[i:]) for i in range(len(parts))]
    return [p] if p else []


def wanted_guides(decisions, task: str | None) -> list:
    """The guides whose tags the task names, as whole words in any case."""
    def named(tag: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(tag)}(?!\w)", task or "", re.IGNORECASE) is not None

    out, left = [], GUIDE_CHARS
    for r in decisions:
        tags = {t.lower() for t in r["tags"] or []}
        if GUIDE_TAG in tags and any(named(t) for t in tags - {GUIDE_TAG}) and len(r["body"] or "") <= left:
            out.append(r)
            left -= len(r["body"] or "")
    return out


def _meta(row, now: datetime, *, kind: bool = False) -> list[str]:
    m = []
    if kind:
        m.append(row["kind"])
    if row["project"] is None:
        m.append("global")
    if row["priority"] != "normal":
        m.append(row["priority"])
    if row["status"] not in ("open", "active", "recorded"):
        m.append(row["status"].replace("_", " "))
    if row["due_at"]:
        m.append("due " + row["due_at"].strftime("%Y-%m-%d"))
    for f in attention_flags(row, now):
        m.append(f.replace("_", " ").upper() if f in ("overdue", "triggered") else f.replace("_", " "))
    if row["kind"] == "change":
        m.append(f"{row['author']}, {row['created_at'].strftime('%Y-%m-%d')}")
    return m


async def get_briefing(
    conn: AsyncConnection,
    caller: Caller,
    project: str | None = None,
    *,
    paths: list[str] | None = None,
    task: str | None = None,
    since_days: int = 7,
    budget: int = DEFAULT_BUDGET,
) -> str:
    caller.require("read")
    proj = await resolve_project(conn, caller, project) if project else await _default_project(conn, caller)
    if proj is None:
        raise InvalidArgument("pass project: the repository's folder name in lower case (list_projects shows them; create_project adds a missing one)")
    since_days = max(1, min(int(since_days), 90))
    budget = max(1000, min(int(budget), 50_000))
    now = datetime.now(timezone.utc)

    params: dict = {"pid": proj["id"], "pgid": proj["group_id"]}
    where = _visibility(caller, params) + [
        "e.archived_at IS NULL",
        "(e.project_id = :pid OR (e.project_id IS NULL AND e.group_id = :pgid))",
    ]
    rows = (await conn.execute(text(f"""
        SELECT {COLS} FROM {FROM}
         WHERE {' AND '.join(where)} AND (
               (e.kind = 'decision'    AND e.status = 'active')
            OR (e.kind = 'requirement' AND e.status IN ('open', 'in_progress'))
            OR (e.kind = 'reminder'    AND e.status IN ('open', 'snoozed'))
            OR  e.kind = 'change')
         ORDER BY e.updated_at DESC
         LIMIT 2000
    """), params)).mappings().all()

    by_kind: dict[str, list] = {"decision": [], "requirement": [], "reminder": [], "change": []}
    for r in rows:
        by_kind[r["kind"]].append(r)
    listed: set = set()

    def take(rs, **kw) -> list[Item]:
        items = [Item(dict(r), meta=_meta(r, now, **kw)) for r in rs]
        listed.update(i.id for i in items)
        return items

    prio = lambda r: PRIORITY_ORDER[r["priority"]]
    due = lambda r: r["due_at"] or datetime.max.replace(tzinfo=timezone.utc)

    open_work = by_kind["requirement"] + by_kind["reminder"]
    triggered = [r for r in open_work if r["triggered_at"]]
    trig_ids = {r["id"] for r in triggered}
    trig_items = take(sorted(triggered, key=lambda r: r["triggered_at"], reverse=True), kind=True)
    details = await trigger_details(conn, [i.id for i in trig_items])
    for i in trig_items:
        if t := details.get(i.id):
            subject = (t["message"] or "").split("\n", 1)[0][:80]
            i.note = f"commit {t['sha'][:10]} touched {t['trigger_path']}" + (f" (\"{subject}\")" if subject else "")
    parts = [Part("Triggered by a commit", trig_items)]

    rules = sorted(by_kind["decision"], key=lambda r: (prio(r), -r["updated_at"].timestamp()))
    guides = wanted_guides(rules, task)
    rule_items = take(rules)
    for i in rule_items:
        i.seen_above = any(i.id == g["id"] for g in guides)
    parts.append(Part("Rules", rule_items))

    parts.append(Part("Open requirements", take(sorted(
        (r for r in by_kind["requirement"] if r["id"] not in trig_ids), key=lambda r: (prio(r), due(r))))))

    def reminder_due(r) -> bool:
        f = attention_flags(r, now)
        if r["status"] == "snoozed":
            return "snooze_ended" in f
        return r["due_at"] is None or "overdue" in f or "due_soon" in f
    due_rem = [r for r in by_kind["reminder"] if r["id"] not in trig_ids and reminder_due(r)]
    parts.append(Part("Due reminders", take(sorted(
        due_rem, key=lambda r: ("overdue" not in attention_flags(r, now), prio(r), due(r))))))

    # 4. Path matches: open entries and changes whose globs match a passed path.
    path_items: list[Item] = []
    wanted = [(p, path_candidates(p)) for p in (paths or []) if p and p.strip()]
    if wanted:
        specs: dict[tuple, pathspec.PathSpec] = {}
        for r in rows:
            if not r["paths"]:
                continue
            key = tuple(r["paths"])
            spec = specs.get(key) or specs.setdefault(key, pathspec.PathSpec.from_lines("gitignore", key))
            hit = next((orig for orig, cands in wanted if any(spec.match_file(c) for c in cands)), None)
            if hit is None:
                continue
            item = Item(dict(r), meta=_meta(r, now, kind=True), note=f"matches {hit}",
                        seen_above=r["id"] in listed)
            path_items.append(item)
        # Open work before history; history newest first.
        path_items.sort(key=lambda i: (i.row["kind"] == "change", -i.row["updated_at"].timestamp()))
        path_items = path_items[:PATH_MATCHES]
        listed.update(i.id for i in path_items)
    parts.append(Part("Matching your paths", path_items))

    cutoff = now - timedelta(days=since_days)
    recent = [r for r in by_kind["change"] if r["created_at"] >= cutoff and r["id"] not in listed]
    parts.append(Part(f"Recent changes, last {since_days} days",
                      take(sorted(recent, key=lambda r: r["created_at"], reverse=True))))

    # 6. Task matches: search, skipping anything already listed.
    task_items: list[Item] = []
    search_line = "Search: no task given."
    if task and task.strip():
        res = await search(conn, caller, task, project=proj["slug"], limit=30,
                           status=["recorded", "open", "in_progress", "snoozed", "active"])
        how = {"all": "all its words", "any": "some of its words", "substring": "a substring",
               "vector": "meaning only", "none": "nothing"}[res["match"]]
        search_line = (f"Search: hybrid (keyword and meaning); task matched {how}." if res["semantic"] else
                       f"Search: keyword only (semantic: false: {res.get('semantic_note')}); task matched {how}.")
        ids = [h["id"] for h in res["hits"] if h["id"] not in {str(x) for x in listed}][:TASK_MATCHES]
        if ids:
            by_id = {str(r["id"]): r for r in rows}
            extra = (await conn.execute(text(f"SELECT {COLS} FROM {FROM} WHERE e.id = ANY(CAST(:ids AS uuid[]))"),
                                        {"ids": ids})).mappings().all()
            by_id.update({str(r["id"]): r for r in extra})
            task_items = [Item(dict(by_id[i]), meta=_meta(by_id[i], now, kind=True)) for i in ids if i in by_id]
    parts.append(Part("Related to your task", task_items))

    header = [
        f"# Briefing: {proj['slug']} · {now.strftime('%Y-%m-%d %H:%M UTC')}",
        "Rules apply to your work; follow them. Bodies are cut to "
        f"{BODY_CHARS} characters: get_entry(id) has the full text, links and commits.",
        search_line,
    ]
    header += await briefing_lines(conn, caller, proj["slug"], since_days)
    if not any(p.items for p in parts):
        header.append("\nNothing is recorded for this project yet. Record decisions, requirements and "
                      "reminders as they come up, and record_change when you finish.")
    if guides:
        whole = "\n" + "".join(
            f"# Guide for this task: {g['title']} [{short_id(g['id'])}]\n\n{(g['body'] or '').strip()}\n\n"
            for g in guides) + "# Entries"
        header.append(whole)
        budget += len(whole) + 1
    return _fit(header, parts, budget)


FIRST_TITLES = 3
_MORE = len("- …and 0000 more (search or get_entry for the rest)") + 1


def _fit(header: list[str], parts: list[Part], budget: int) -> str:
    """Fit the parts into the budget without starving the later ones.

    1. Every part gets its first few titles, in order.
    2. Then the rest of each part's titles, in order, while they fit; a part
       that overflows says how many more there are.
    3. Then bodies, item by item in the same order, while the budget lasts.

    Filling greedily from the top, bodies and all, would let a long list of
    rules crowd out the due reminders, which are the point of a briefing.
    Costs are kept as running sums: re-rendering after every item is
    quadratic, and a busy project has hundreds of entries.
    """
    head = "\n".join(header)
    live = [p for p in parts if p.items]
    used = len(head) + 2 + sum(len(f"## {p.title} ({len(p.items)})") + 2 + _MORE for p in live)
    for p in live:
        p.shown = 0

    def grow_titles(p: Part, upto: int) -> bool:
        nonlocal used
        while p.shown < min(upto, len(p.items)):
            cost = len(p.items[p.shown].line()) + 1
            if used + cost > budget:
                return False
            used += cost
            p.shown += 1
        return True

    for p in live:
        grow_titles(p, FIRST_TITLES)
    for p in live:
        if not grow_titles(p, len(p.items)):
            break
    for p in live:
        for i in p.items[: p.shown]:
            if i.seen_above:
                continue
            i.full = True
            cost = len(i.render()) - len(i.line())
            if used + cost > budget:
                i.full = False
                continue
            used += cost
    return head + "\n\n" + "\n\n".join(p.render() for p in live) + "\n"
