"""Projects, clients and tokens. Agents never reach these; the web UI (admin
scope) and the `mimir` command line do."""

from __future__ import annotations

import hashlib
import re
import secrets
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .errors import Forbidden, InvalidArgument, NotFound
from .model import SCOPES, Caller

TOKEN_PREFIX = "mm_"
# Tokens issued while the project was called Hivemind start with hm_; they stay
# valid (tokens are checked by hash, the prefix only rejects junk early).
TOKEN_PREFIXES = ("mm_", "hm_")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9\-_]{0,62}$")


def new_token() -> str:
    """mm_ followed by 32 random bytes in base64url."""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    # Tokens are long and random, so a fast hash is enough (spec, Auth).
    return hashlib.sha256(token.encode()).hexdigest()


def _check_slug(slug: str) -> str:
    slug = slug.strip().lower()
    if slug == "global":
        raise InvalidArgument("'global' is reserved: it means entries that belong to no project")
    if not _SLUG.match(slug):
        raise InvalidArgument("slug: lower-case letters, digits, '-' and '_', starting with a letter or digit")
    return slug


async def caller_for_client(conn: AsyncConnection, client_id: UUID | str) -> Caller | None:
    row = (await conn.execute(text("""
        SELECT id, name, scopes, group_ids, project_ids, default_project_id
          FROM clients WHERE id = :i AND revoked_at IS NULL
    """), {"i": UUID(str(client_id))})).mappings().first()
    if row is None:
        return None
    return Caller(
        client_id=row["id"], name=row["name"], scopes=frozenset(row["scopes"]),
        group_ids=tuple(row["group_ids"]), project_ids=tuple(row["project_ids"]),
        default_project_id=row["default_project_id"],
    )


async def client_by_token(conn: AsyncConnection, token: str):
    if not token.startswith(TOKEN_PREFIXES):
        return None
    return (await conn.execute(text("""
        UPDATE clients SET last_seen_at = now()
         WHERE token_hash = :h AND revoked_at IS NULL
         RETURNING id, name, scopes
    """), {"h": hash_token(token)})).mappings().first()


async def caller_by_token(conn: AsyncConnection, token: str) -> Caller | None:
    """For a client that calls every few seconds: last_seen_at is written at
    most once a minute."""
    if not token.startswith(TOKEN_PREFIXES):
        return None
    row = (await conn.execute(text("SELECT id FROM clients WHERE token_hash = :h AND revoked_at IS NULL"),
                              {"h": hash_token(token)})).first()
    if row is None:
        return None
    await conn.execute(text("""
        UPDATE clients SET last_seen_at = now()
         WHERE id = :i AND (last_seen_at IS NULL OR last_seen_at < now() - interval '1 minute')
    """), {"i": row[0]})
    return await caller_for_client(conn, row[0])


# ---- groups and projects ---------------------------------------------------

async def list_groups(conn: AsyncConnection) -> list[dict]:
    rows = (await conn.execute(text("SELECT id, slug, name FROM project_groups ORDER BY slug"))).mappings().all()
    return [dict(r) for r in rows]


async def create_project(conn: AsyncConnection, caller: Caller, slug: str, name: str,
                         group: str = "private", description: str = "") -> dict:
    if not caller.is_admin:
        raise Forbidden("creating projects needs the admin scope")
    slug = _check_slug(slug)
    g = (await conn.execute(text("SELECT id FROM project_groups WHERE slug = :s"), {"s": group})).first()
    if g is None:
        raise NotFound(f"no project group '{group}'")
    if (await conn.execute(text("SELECT 1 FROM projects WHERE slug = :s"), {"s": slug})).first():
        raise InvalidArgument(f"a project '{slug}' already exists")
    row = (await conn.execute(text("""
        INSERT INTO projects (group_id, slug, name, description)
        VALUES (:g, :s, :n, :d) RETURNING id, slug, name
    """), {"g": g[0], "s": slug, "n": name.strip() or slug, "d": description})).mappings().one()
    return dict(row)


async def ensure_project(conn: AsyncConnection, caller: Caller, slug: str, name: str = "",
                         description: str = "") -> dict:
    """The agents' create_project: makes the project if it is missing and
    returns it either way (created says which), so an agent opening a new
    repository can set its project up without the web UI. Projects go into
    the `private` group; Mímir holds private projects only.

    A token limited to certain projects cannot add one: its owner chose
    which projects it reaches, and a new project would widen that."""
    caller.require("write")
    slug = _check_slug(slug)
    row = (await conn.execute(text("SELECT id, group_id, slug, name, description FROM projects WHERE slug = :s"),
                              {"s": slug})).mappings().first()
    if row is not None:
        if not caller.may_see(row["group_id"], row["id"]):
            raise Forbidden(f"this token may not use project '{slug}'")
        return {"slug": row["slug"], "name": row["name"], "description": row["description"], "created": False}
    if caller.project_ids:
        raise Forbidden("this token is limited to certain projects; add the project in the web UI")
    g = (await conn.execute(text("SELECT id FROM project_groups WHERE slug = 'private'"))).first()
    if g is None:
        raise NotFound("no project group 'private'")
    if caller.group_ids and g[0] not in caller.group_ids:
        raise Forbidden("this token may not write to the private group")
    row = (await conn.execute(text("""
        INSERT INTO projects (group_id, slug, name, description)
        VALUES (:g, :s, :n, :d) RETURNING slug, name, description
    """), {"g": g[0], "s": slug, "n": (name or "").strip() or slug, "d": (description or "").strip()})).mappings().one()
    return {**dict(row), "created": True}


# ---- clients and tokens ----------------------------------------------------

async def update_project(conn: AsyncConnection, caller: Caller, slug: str, *, name: str,
                         description: str = "") -> dict:
    """Name and description only: the slug is what agents and hooks pass,
    so it never changes."""
    if not caller.is_admin:
        raise Forbidden("projects are managed in the web UI")
    row = (await conn.execute(text("""
        UPDATE projects SET name = :n, description = :d WHERE slug = :s RETURNING id, slug, name, description
    """), {"s": slug, "n": (name or "").strip() or slug, "d": (description or "").strip()})).mappings().first()
    if row is None:
        raise NotFound(f"no project '{slug}'")
    return dict(row)


async def create_client(conn: AsyncConnection, caller: Caller | None, name: str, *,
                        scopes=("read", "write"), default_project: str | None = None,
                        projects=(), groups=(), token: str | None = None) -> tuple[dict, str]:
    """Create a client and return it with its token. The token is shown once
    and only its hash is stored. `caller` None is the bootstrap path."""
    if caller is not None and not caller.is_admin:
        raise Forbidden("managing clients needs the admin scope")
    name = name.strip()
    if not name:
        raise InvalidArgument("a client needs a name")
    scopes = sorted(set(scopes))
    if not scopes or any(s not in SCOPES for s in scopes):
        raise InvalidArgument(f"scopes must be some of {', '.join(SCOPES)}")
    if (await conn.execute(text("SELECT 1 FROM clients WHERE name = :n"), {"n": name})).first():
        raise InvalidArgument(f"a client named '{name}' already exists")

    async def project_id(slug):
        r = (await conn.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": slug})).first()
        if r is None:
            raise NotFound(f"no project '{slug}'")
        return r[0]

    async def group_id(slug):
        r = (await conn.execute(text("SELECT id FROM project_groups WHERE slug = :s"), {"s": slug})).first()
        if r is None:
            raise NotFound(f"no project group '{slug}'")
        return r[0]

    token = token or new_token()
    if not token.startswith(TOKEN_PREFIXES) or len(token) < 24:
        raise InvalidArgument("a token starts with mm_ (or the older hm_) and is at least 24 characters")
    row = (await conn.execute(text("""
        INSERT INTO clients (name, token_hash, token_prefix, scopes, group_ids, project_ids, default_project_id)
        VALUES (:n, :h, :p, CAST(:sc AS text[]), CAST(:g AS uuid[]), CAST(:pr AS uuid[]), :d)
        RETURNING id, name, token_prefix, scopes, created_at
    """), {
        "n": name, "h": hash_token(token), "p": token[:8], "sc": scopes,
        "g": [await group_id(s) for s in groups], "pr": [await project_id(s) for s in projects],
        "d": await project_id(default_project) if default_project else None,
    })).mappings().one()
    return dict(row), token


async def list_clients(conn: AsyncConnection, caller: Caller) -> list[dict]:
    if not caller.is_admin:
        raise Forbidden("managing clients needs the admin scope")
    rows = (await conn.execute(text("""
        SELECT c.id, c.name, c.token_prefix, c.scopes, c.created_at, c.last_seen_at, c.revoked_at,
               p.slug AS default_project,
               (SELECT count(*) FROM entries e WHERE e.created_by = c.id AND e.deleted_at IS NULL) AS entries
          FROM clients c LEFT JOIN projects p ON p.id = c.default_project_id
         ORDER BY c.revoked_at NULLS FIRST, c.last_seen_at DESC NULLS LAST, c.name
    """))).mappings().all()
    return [dict(r) for r in rows]


async def revoke_client(conn: AsyncConnection, caller: Caller, client_id: str) -> None:
    if not caller.is_admin:
        raise Forbidden("managing clients needs the admin scope")
    if UUID(str(client_id)) == caller.client_id:
        raise InvalidArgument("you cannot revoke the token you are signed in with")
    await conn.execute(text("UPDATE clients SET revoked_at = now() WHERE id = :i AND revoked_at IS NULL"),
                       {"i": UUID(str(client_id))})


TAILSCALE_CLIENT_PREFIX = "tailscale:"


async def tailscale_client(conn: AsyncConnection, login: str):
    """The admin client a Tailscale login signs in to the web UI as, made on
    its first sign-in. Its token is random and never shown: it exists so the
    person's edits have an author and so revoking it on Clients & tokens
    locks that login out. Returns None once it has been revoked."""
    name = TAILSCALE_CLIENT_PREFIX + login
    row = (await conn.execute(text("""
        UPDATE clients SET last_seen_at = now() WHERE name = :n RETURNING id, revoked_at
    """), {"n": name})).mappings().first()
    if row is None:
        made, _ = await create_client(conn, None, name, scopes=("admin", "read", "write"))
        return made["id"]
    return None if row["revoked_at"] else row["id"]


async def bootstrap_admin(conn: AsyncConnection, token: str | None) -> bool:
    """On an empty database, create the first admin from BOOTSTRAP_ADMIN_TOKEN.
    Returns whether it did."""
    if not token:
        return False
    if (await conn.execute(text("SELECT 1 FROM clients LIMIT 1"))).first():
        return False
    await create_client(conn, None, "admin", scopes=("admin", "read", "write"), token=token)
    return True
