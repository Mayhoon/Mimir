"""The Krea queue: prompts for the picture generator on the owner's PC.

Mímir only keeps the list and the switch. A worker on the PC with the GPU
(mimir.krea_worker) asks for the next prompt, draws it and reports back; it
asks only while the graphics card is free.

The switch is off by default and turns itself off when the queue is empty or
its time is up. So prompts added next week never load the GPU because
someone pressed Start last night.

A job a worker holds carries its attempt number. Stopping, cancelling or
losing the worker takes the job away from that attempt: its next beat says
so, and whatever it reports afterwards is ignored.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ..krea_names import file_name, folder_name
from .entries import _default_project, resolve_project
from .errors import Forbidden, InvalidArgument, NotFound
from .model import Caller, check_priority

STATUSES = ("queued", "running", "done", "failed", "cancelled")
MAX_ADD = 200
MAX_QUEUED = 2000
MAX_COUNT = 8
MAX_MINUTES = 24 * 60
# A worker beats every few seconds while it draws; after this long it is gone.
LOST_AFTER = timedelta(minutes=3)
ONLINE_WITHIN = timedelta(seconds=90)
SEEN_EVERY = timedelta(seconds=30)
# A missing model or a full disk fails every job alike: stop instead of
# burning through the whole queue.
FAILURES_TO_STOP = 3

COLS = """j.id, j.batch, j.name, j.prompt, j.width, j.height, j.seed, j.count, j.init_image, j.mask_image, j.strength,
          j.pixel_lora, j.priority, j.status, j.attempts, j.created_at, j.started_at, j.finished_at, j.seconds,
          j.files, j.error, j.progress, p.slug AS project, c.name AS author"""
FROM = "krea_jobs j JOIN projects p ON p.id = j.project_id LEFT JOIN clients c ON c.id = j.created_by"
ORDER = "CASE j.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, j.seq"


# Every open job's place in the queue, over all projects: there is one graphics
# card, so a project's own list would hide what is drawn before it.
PLACES = f"""(SELECT j.id, row_number() OVER w AS position, sum(j.count) OVER w - j.count AS before
                FROM krea_jobs j WHERE j.status IN ('queued', 'running')
              WINDOW w AS (ORDER BY j.status = 'queued', {ORDER}))"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(timezone.utc).isoformat(timespec="seconds") if v else None


def _job(r) -> dict:
    d = dict(r)
    d["id"] = str(d["id"])
    d["short_id"] = d["id"][:8]
    d["files"] = list(d["files"])
    for k in ("strength", "seconds"):       # real columns: 28.8 comes back as 28.799999
        if d[k] is not None:
            d[k] = round(d[k], 3)
    for k in ("created_at", "started_at", "finished_at"):
        d[k] = _iso(d[k])
    # A job that was stopped goes back into the queue and begins anew.
    d["progress"] = _read(d["progress"]) if d["status"] in ("running", "done", "failed") else None
    return d


def _read(v) -> dict | None:
    return json.loads(v) if isinstance(v, str) else v


def _folder(out: str | None, project: str, batch: str, file: str | None = None) -> str | None:
    """Where a batch's pictures are, or will be once the worker has said where it draws."""
    if file:
        return file.replace("\\", "/").rsplit("/", 1)[0]
    return f"{out}/{folder_name(project, batch)}" if out else None


def _progress(p) -> str | None:
    """The worker's report on a run, cut down to what the page shows."""
    if not isinstance(p, dict):
        return None

    def num(v, top: float):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= top else None

    pictures = p.get("pictures") if isinstance(p.get("pictures"), list) else []
    remarks = p.get("remarks") if isinstance(p.get("remarks"), list) else []
    return json.dumps({
        "phase": p["phase"] if p.get("phase") in ("loading", "drawing", "saving") else "loading",
        "pictures": [{"seed": num(x.get("seed"), 2**32), "step": num(x.get("step"), 1000),
                      "steps": num(x.get("steps"), 1000), "seconds": num(x.get("seconds"), 1e6)}
                     for x in pictures[:MAX_COUNT] if isinstance(x, dict)],
        # Postgres takes no NUL character, not even in JSON.
        "remarks": [str(r)[:300].replace("\0", "") for r in remarks[:5]]})


def pictures(job: dict) -> list[dict]:
    """A job's pictures one by one: its file, seed, state and how far it is.
    One prompt makes up to eight, and they are drawn one after the other."""
    said = (job["progress"] or {}).get("pictures", [])
    saving = (job["progress"] or {}).get("phase") == "saving"
    out = []
    for i in range(job["count"]):
        p = said[i] if i < len(said) else {}
        state = {"done": "drawn", "queued": "waiting"}.get(job["status"], job["status"])
        if job["status"] == "running":
            if saving:
                state = "saving"
            elif not p:
                state = "loading" if i == 0 else "waiting"
            else:
                state = "drawing" if p.get("seconds") is None else "painted"
        file = job["files"][i] if i < len(job["files"]) else None
        out.append({"number": i + 1, "state": state, "seed": p.get("seed") or job["seed"] + i,
                    "step": p.get("step"), "steps": p.get("steps"), "seconds": p.get("seconds"),
                    "file": file.replace("\\", "/").rsplit("/", 1)[-1] if file
                            else file_name(job["name"], job["short_id"], i + 1)})
    return out


def _visible(caller: Caller, params: dict) -> str:
    where = ["true"]
    if caller.group_ids:
        params["_gids"] = list(caller.group_ids)
        where.append("p.group_id = ANY(CAST(:_gids AS uuid[]))")
    if caller.project_ids:
        params["_pids"] = list(caller.project_ids)
        where.append("p.id = ANY(CAST(:_pids AS uuid[]))")
    return " AND ".join(where)


def _int(value, what: str, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise InvalidArgument(f"{what} must be a whole number")
    if not low <= n <= high:
        raise InvalidArgument(f"{what} must be from {low} to {high}")
    return n


def _side(value, what: str) -> int:
    n = _int(value, what, 256, 2048)
    if n % 64:
        raise InvalidArgument(f"{what} must be a multiple of 64")
    return n


def _prompt(p: dict, i: int) -> dict:
    prompt = str(p.get("prompt") or "").strip()
    if not prompt or len(prompt) > 4000:
        raise InvalidArgument(f"prompt {i}: from 1 to 4000 characters")
    init = str(p.get("init_image") or "").strip() or None
    strength = p.get("strength")
    if init is None and strength is not None:
        raise InvalidArgument(f"prompt {i}: strength needs an init_image to start from")
    if init is not None:
        strength = 0.5 if strength is None else float(strength)
        if not 0 < strength <= 1:
            raise InvalidArgument(f"prompt {i}: strength must be above 0 and at most 1")
    mask = str(p.get("mask_image") or "").strip() or None
    if mask and init is None:
        raise InvalidArgument(f"prompt {i}: mask_image needs an init_image, the picture of which it keeps a part")
    return {"prompt": prompt, "name": str(p.get("name") or "").strip()[:80] or f"picture-{i:03d}",
            "seed": _int(p.get("seed", 1), f"prompt {i}: seed", 0, 2**31 - 1), "init": init, "mask": mask, "strength": strength}


# ---- agents and people -------------------------------------------------------

async def add(conn: AsyncConnection, caller: Caller, project: str | None, batch: str, prompts: list[dict], *,
              width: int = 1024, height: int = 1024, count: int = 1, pixel_lora: bool = False,
              priority: str = "normal") -> dict:
    caller.require("write")
    proj = await resolve_project(conn, caller, project) if project else await _default_project(conn, caller)
    if proj is None:
        raise InvalidArgument("pass project: the repository's folder name in lower case")
    batch = (batch or "").strip()[:80]
    if not batch:
        raise InvalidArgument("batch: a short name for these prompts, e.g. 'block textures'")
    if not prompts or len(prompts) > MAX_ADD:
        raise InvalidArgument(f"from 1 to {MAX_ADD} prompts per call")
    shared = {"p": proj["id"], "b": batch, "w": _side(width, "width"), "h": _side(height, "height"),
              "n": _int(count, "count", 1, MAX_COUNT), "l": bool(pixel_lora), "pr": check_priority(priority),
              "c": caller.client_id}
    rows = [_prompt(p, i) for i, p in enumerate(prompts, 1)]
    queued = (await conn.execute(text("SELECT count(*) FROM krea_jobs WHERE status = 'queued'"))).scalar_one()
    if queued + len(rows) > MAX_QUEUED:
        raise InvalidArgument(f"the queue holds at most {MAX_QUEUED} prompts; {queued} are waiting")
    ids = []
    for r in rows:
        ids.append(str((await conn.execute(text("""
            INSERT INTO krea_jobs (project_id, batch, name, prompt, width, height, seed, count, init_image,
                                   mask_image, strength, pixel_lora, priority, created_by)
            VALUES (:p, :b, :name, :prompt, :w, :h, :seed, :n, :init, :mask, :strength, :l, :pr, :c) RETURNING id
        """), {**shared, **r})).scalar_one())[:8])
    s = await state(conn, caller)
    return {"batch": batch, "added": len(ids), "ids": ids, "queued": s["queued"], "running": s["running"],
            "folder": _folder(s["worker"]["out"], proj["slug"], batch)}


async def _row(conn: AsyncConnection, *, lock: bool = False):
    return (await conn.execute(text(f"""
        SELECT q.*, c.name AS changed_by_name FROM krea_queue q LEFT JOIN clients c ON c.id = q.changed_by
        {'FOR UPDATE OF q' if lock else ''}
    """))).mappings().one()


async def _per_picture(conn: AsyncConnection) -> float | None:
    """Seconds a picture took lately."""
    return (await conn.execute(text("""
        SELECT sum(seconds) / sum(count) FROM (
            SELECT seconds, count FROM krea_jobs WHERE status = 'done' AND seconds IS NOT NULL
             ORDER BY finished_at DESC LIMIT 20) x
    """))).scalar_one()


async def state(conn: AsyncConnection, caller: Caller) -> dict:
    """The switch, the worker, and how much is waiting (over every project:
    there is one graphics card)."""
    caller.require("read")
    q = await _row(conn)
    n = (await conn.execute(text("""
        SELECT count(*) FILTER (WHERE status = 'queued') AS queued,
               coalesce(sum(count) FILTER (WHERE status IN ('queued', 'running')), 0) AS pictures
          FROM krea_jobs WHERE status IN ('queued', 'running')
    """))).mappings().one()
    per = await _per_picture(conn)
    seen = q["worker_seen_at"]
    return {
        "running": q["running"], "stop_at": _iso(q["stop_at"]) if q["running"] else None, "note": q["note"],
        "stops_in_minutes": max(0, round((q["stop_at"] - _now()).total_seconds() / 60))
                            if q["running"] and q["stop_at"] else None,
        "changed_by": q["changed_by_name"], "changed_at": _iso(q["changed_at"]),
        "queued": n["queued"], "pictures_left": int(n["pictures"]),
        "minutes_left": round(n["pictures"] * per / 60) if per else None,
        "worker": {"online": bool(seen and _now() - seen < ONLINE_WITHIN), "host": q["worker_host"],
                   "note": q["worker_note"], "seen_at": _iso(seen), "out": q["worker_out"]},
    }


async def _switch(conn: AsyncConnection, on: bool, *, by: UUID | None = None, note: str = "",
                  stop_at: datetime | None = None) -> None:
    await conn.execute(text("""
        UPDATE krea_queue SET running = :on, stop_at = :at, changed_by = :by, changed_at = now(), note = :n
    """), {"on": on, "at": stop_at, "by": by, "n": note})


async def start(conn: AsyncConnection, caller: Caller, minutes: int | None = None) -> dict:
    caller.require("write")
    await _row(conn, lock=True)
    if not (await conn.execute(text(
            "SELECT 1 FROM krea_jobs WHERE status IN ('queued', 'running') LIMIT 1"))).first():
        raise InvalidArgument("the queue is empty: add prompts first")
    at = _now() + timedelta(minutes=_int(minutes, "minutes", 1, MAX_MINUTES)) if minutes else None
    await _switch(conn, True, by=caller.client_id, stop_at=at)
    return await state(conn, caller)


async def stop(conn: AsyncConnection, caller: Caller) -> dict:
    """At once: the picture being drawn goes back into the queue, and the
    worker ends it on its next beat."""
    caller.require("write")
    await _row(conn, lock=True)
    await _switch(conn, False, by=caller.client_id)
    await conn.execute(text("UPDATE krea_jobs SET status = 'queued' WHERE status = 'running'"))
    return await state(conn, caller)


async def _stop_if_empty(conn: AsyncConnection) -> None:
    if not (await conn.execute(text(
            "SELECT 1 FROM krea_jobs WHERE status IN ('queued', 'running') LIMIT 1"))).first():
        if (await _row(conn))["running"]:
            await _switch(conn, False, note="Everything is drawn.")


async def _which(conn: AsyncConnection, caller: Caller, params: dict, project: str | None, batch: str | None,
                 status: list[str] | None) -> str:
    where = [_visible(caller, params)]
    if project:
        params["pid"] = (await resolve_project(conn, caller, project))["id"]
        where.append("j.project_id = :pid")
    if batch:
        params["b"] = batch.strip()
        where.append("j.batch = :b")
    if status:
        if any(s not in STATUSES for s in status):
            raise InvalidArgument(f"status must be some of {', '.join(STATUSES)}")
        params["st"] = list(status)
        where.append("j.status = ANY(CAST(:st AS text[]))")
    return " AND ".join(where)


async def count(conn: AsyncConnection, caller: Caller, *, project: str | None = None, batch: str | None = None,
                status: list[str] | None = None) -> int:
    caller.require("read")
    params: dict = {}
    where = await _which(conn, caller, params, project, batch, status)
    return (await conn.execute(text(f"SELECT count(*) FROM {FROM} WHERE {where}"), params)).scalar_one()


async def jobs(conn: AsyncConnection, caller: Caller, *, project: str | None = None, batch: str | None = None,
               status: list[str] | None = None, limit: int = 50) -> list[dict]:
    """Open jobs in the order they will be drawn, then finished ones, newest
    first. An open one says its place in the whole queue, and about how many
    minutes of drawing come before it."""
    caller.require("read")
    params: dict = {"lim": max(1, min(int(limit), 500))}
    where = await _which(conn, caller, params, project, batch, status)
    per, worker_out = await _per_picture(conn), (await _row(conn))["worker_out"]
    rows = (await conn.execute(text(f"""
        SELECT {COLS}, o.position, o.before FROM {FROM} LEFT JOIN {PLACES} o ON o.id = j.id WHERE {where}
         ORDER BY CASE j.status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                  j.finished_at DESC NULLS LAST, {ORDER} LIMIT :lim
    """), params)).mappings().all()
    out = []
    for r in rows:
        d = _job(r)
        before = d.pop("before")
        d["minutes_before"] = round(int(before) * per / 60) if before is not None and per else None
        d["folder"] = _folder(worker_out, d["project"], d["batch"], d["files"][0] if d["files"] else None)
        out.append(d)
    return out


async def batches(conn: AsyncConnection, caller: Caller, *, project: str | None = None, days: int = 30) -> list[dict]:
    """Batches with work left, in the order they are drawn, then those finished in the last `days` days."""
    caller.require("read")
    params: dict = {"cut": _now() - timedelta(days=days)}
    where = [_visible(caller, params)]
    if project:
        params["pid"] = (await resolve_project(conn, caller, project))["id"]
        where.append("j.project_id = :pid")
    rows = (await conn.execute(text(f"""
        SELECT p.slug AS project, j.batch, count(*) AS total,
               count(*) FILTER (WHERE j.status = 'done') AS done,
               count(*) FILTER (WHERE j.status = 'failed') AS failed,
               count(*) FILTER (WHERE j.status = 'cancelled') AS cancelled,
               count(*) FILTER (WHERE j.status IN ('queued', 'running')) AS waiting,
               max(j.finished_at) AS last,
               (array_agg(j.files[1] ORDER BY j.finished_at DESC) FILTER (WHERE j.status = 'done'))[1] AS file
          FROM {FROM} WHERE {' AND '.join(where)}
         GROUP BY p.slug, j.batch
        HAVING count(*) FILTER (WHERE j.status IN ('queued', 'running')) > 0 OR max(j.finished_at) >= :cut
         ORDER BY count(*) FILTER (WHERE j.status IN ('queued', 'running')) = 0,
                  min(CASE j.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END)
                      FILTER (WHERE j.status IN ('queued', 'running')),
                  min(j.seq) FILTER (WHERE j.status IN ('queued', 'running')),
                  max(j.finished_at) DESC NULLS LAST
    """), params)).mappings().all()
    worker_out = (await _row(conn))["worker_out"]
    out = []
    for r in rows:
        d = dict(r)
        d["last"] = _iso(d["last"])
        d["folder"] = _folder(worker_out, d["project"], d["batch"], d.pop("file"))
        out.append(d)
    return out


async def overview(conn: AsyncConnection, caller: Caller, *, project: str | None = None, batch: str | None = None,
                   status: list[str] | None = None, limit: int = 50) -> dict:
    """What an agent sees: the queue, its batches, and the jobs it asked for."""
    return {**await state(conn, caller), "batches": await batches(conn, caller, project=project),
            "jobs": await jobs(conn, caller, project=project, batch=batch, status=status, limit=limit)}


async def _pick(conn: AsyncConnection, caller: Caller, *, ids: list[str] | None, project: str | None,
                batch: str | None, statuses: tuple[str, ...]) -> list:
    if not ids and not (project and batch):
        raise InvalidArgument("pass ids, or project and batch")
    params: dict = {"st": list(statuses)}
    where = [_visible(caller, params), "j.status = ANY(CAST(:st AS text[]))"]
    if ids:
        ids = [str(i).strip().lower() for i in ids]
        if any(len(i) < 8 or not set(i) <= set("0123456789abcdef-") for i in ids):
            raise InvalidArgument("ids: job ids or their 8-character short ids")
        params["ids"] = [i[:8] for i in ids]
        where.append("left(j.id::text, 8) = ANY(CAST(:ids AS text[]))")
    if project:
        params["pid"] = (await resolve_project(conn, caller, project))["id"]
        where.append("j.project_id = :pid")
    if batch:
        params["b"] = batch.strip()
        where.append("j.batch = :b")
    rows = (await conn.execute(text(f"""
        SELECT j.id, j.created_by FROM {FROM} WHERE {' AND '.join(where)} FOR UPDATE OF j
    """), params)).mappings().all()
    if ids and not rows:
        raise NotFound(f"no such job that is {' or '.join(statuses)}")
    # The same rule as for entries: agents change their own, the web UI any.
    if not caller.is_admin and any(r["created_by"] != caller.client_id for r in rows):
        raise Forbidden("another client added some of these; only the owner can change them, in the web UI")
    return [r["id"] for r in rows]


async def cancel(conn: AsyncConnection, caller: Caller, *, ids: list[str] | None = None,
                 project: str | None = None, batch: str | None = None) -> dict:
    caller.require("write")
    await _row(conn, lock=True)
    found = await _pick(conn, caller, ids=ids, project=project, batch=batch, statuses=("queued", "running"))
    await conn.execute(text("""
        UPDATE krea_jobs SET status = 'cancelled', finished_at = now() WHERE id = ANY(CAST(:i AS uuid[]))
    """), {"i": found})
    await _stop_if_empty(conn)
    return {"cancelled": len(found)}


async def retry(conn: AsyncConnection, caller: Caller, *, ids: list[str] | None = None,
                project: str | None = None, batch: str | None = None) -> dict:
    caller.require("write")
    found = await _pick(conn, caller, ids=ids, project=project, batch=batch, statuses=("failed", "cancelled"))
    await conn.execute(text("""
        UPDATE krea_jobs SET status = 'queued', finished_at = NULL, error = NULL WHERE id = ANY(CAST(:i AS uuid[]))
    """), {"i": found})
    return {"queued": len(found)}


# ---- the worker ------------------------------------------------------------

def _require_worker(caller: Caller) -> None:
    caller.require("write")
    if caller.project_ids or caller.group_ids:
        raise Forbidden("the worker draws for every project: give it a token without a project list")


async def next_job(conn: AsyncConnection, caller: Caller, host: str, *, claim: bool, note: str = "",
                   out: str = "") -> dict:
    """The worker's heartbeat, and with `claim` its request for work."""
    _require_worker(caller)
    q = await _row(conn, lock=True)
    now = _now()
    host, note = str(host)[:80], str(note)[:300]
    out = str(out or "")[:300].rstrip("/") or q["worker_out"]       # a worker from before 0006 does not say
    # Not on every call: the server's disk is an SD card.
    if (q["worker_seen_at"] is None or now - q["worker_seen_at"] > SEEN_EVERY
            or (q["worker_host"], q["worker_note"], q["worker_out"]) != (host, note, out)):
        await conn.execute(text("""
            UPDATE krea_queue SET worker_host = :h, worker_note = :n, worker_out = :o, worker_seen_at = now()
        """), {"h": host, "n": note, "o": out})
    if not q["running"]:
        return {"running": False, "job": None}
    await conn.execute(text("UPDATE krea_jobs SET status = 'queued' WHERE status = 'running' AND beat_at < :t"),
                       {"t": now - LOST_AFTER})
    if q["stop_at"] and q["stop_at"] <= now:
        await _switch(conn, False, note="The time was up.")
        return {"running": False, "job": None}
    if not claim or (await conn.execute(text("SELECT 1 FROM krea_jobs WHERE status = 'running'"))).first():
        return {"running": True, "job": None}
    jid = (await conn.execute(text(
        f"SELECT j.id FROM krea_jobs j WHERE j.status = 'queued' ORDER BY {ORDER} LIMIT 1"))).scalar()
    if jid is None:
        await _stop_if_empty(conn)
        return {"running": False, "job": None}
    await conn.execute(text("""
        UPDATE krea_jobs SET status = 'running', attempts = attempts + 1, started_at = now(), beat_at = now(),
                             error = NULL, progress = NULL WHERE id = :i
    """), {"i": jid})
    row = (await conn.execute(text(f"SELECT {COLS} FROM {FROM} WHERE j.id = :i"), {"i": jid})).mappings().one()
    return {"running": True, "job": _job(row)}


async def beat(conn: AsyncConnection, caller: Caller, job_id: str, attempt: int, progress: dict | None = None) -> dict:
    """Go on drawing? No once the job was stopped, cancelled or given away."""
    _require_worker(caller)
    r = (await conn.execute(text("""
        UPDATE krea_jobs SET beat_at = now(), progress = coalesce(CAST(:p AS jsonb), progress)
         WHERE id = :i AND attempts = :a AND status = 'running' RETURNING 1
    """), {"i": UUID(str(job_id)), "a": int(attempt), "p": _progress(progress)})).first()
    if r:
        await conn.execute(text("UPDATE krea_queue SET worker_seen_at = now() WHERE worker_seen_at < :t"),
                           {"t": _now() - SEEN_EVERY})
    return {"continue": r is not None}


async def finish(conn: AsyncConnection, caller: Caller, job_id: str, attempt: int, status: str, *,
                 files: list[str] | None = None, error: str | None = None, seconds: float | None = None,
                 progress: dict | None = None) -> dict:
    _require_worker(caller)
    if status not in ("done", "failed", "queued"):
        raise InvalidArgument("status must be done, failed or queued")
    q = await _row(conn, lock=True)
    r = (await conn.execute(text("""
        UPDATE krea_jobs SET status = :s, files = CAST(:f AS text[]), error = :e, seconds = :sec,
                             finished_at = CASE WHEN :s = 'queued' THEN NULL ELSE now() END,
                             progress = coalesce(CAST(:p AS jsonb), progress)
         WHERE id = :i AND attempts = :a AND status = 'running' RETURNING 1
    """), {"i": UUID(str(job_id)), "a": int(attempt), "s": status, "f": [str(f) for f in files or []],
           "e": (error or "")[:2000] or None, "sec": seconds, "p": _progress(progress)})).first()
    if r is None:
        return {"accepted": False}
    if status == "failed" and q["running"]:
        last = (await conn.execute(text("""
            SELECT status FROM krea_jobs WHERE status IN ('done', 'failed') AND finished_at >= :t
             ORDER BY finished_at DESC LIMIT :n
        """), {"t": q["changed_at"], "n": FAILURES_TO_STOP})).scalars().all()
        if last == ["failed"] * FAILURES_TO_STOP:
            await _switch(conn, False, note=f"Stopped: {FAILURES_TO_STOP} prompts in a row failed.")
    await _stop_if_empty(conn)
    return {"accepted": True}


async def briefing_lines(conn: AsyncConnection, caller: Caller, project: str, days: int) -> list[str]:
    """For the briefing: whoever queued pictures is usually gone when they are done."""
    out = []
    for b in (await batches(conn, caller, project=project, days=days))[:5]:
        if b["total"] == b["cancelled"]:
            continue
        parts = [f"{b['done']} drawn"] + [f"{b[k]} {k}" for k in ("waiting", "failed") if b[k]]
        out.append(f"Krea batch \"{b['batch']}\": {', '.join(parts)}" + (f" · {b['folder']}" if b["done"] else ""))
    return out
