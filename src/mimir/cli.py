"""`mimir serve` runs the server. The other commands manage projects and
clients from a shell, for setting up before the web UI has those screens."""

from __future__ import annotations

import argparse
import asyncio
import sys


def main(argv: list[str] | None = None) -> None:
    # The name is Mímir: on a Windows console stdout is cp1252, and
    # `mimir snippet >> CLAUDE.md` would write the í as a byte that is not UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="mimir")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="Run the server: MCP at /mcp, web UI at /.")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--reload", action="store_true")

    pr = sub.add_parser("project", help="Create a project.")
    pr.add_argument("slug")
    pr.add_argument("name", nargs="?")
    pr.add_argument("--group", default="private")
    pr.add_argument("--description", default="")

    c = sub.add_parser("client", help="Create a client and print its token (shown once).")
    c.add_argument("name")
    c.add_argument("--scopes", default="read,write")
    c.add_argument("--default-project")
    c.add_argument("--projects", default="", help="Comma-separated allow-list; empty = all.")

    sub.add_parser("clients", help="List clients.")

    sn = sub.add_parser("snippet", help="Print the agent snippet: for ~/.claude/CLAUDE.md, or for one repository.")
    sn.add_argument("--project", help="Name this project (for a repository's CLAUDE.md or AGENTS.md).")

    sub.add_parser("krea-worker", help="Draw the Krea queue on this PC (settings: see mimir/krea_worker.py).")

    args = p.parse_args(argv)
    if args.cmd == "serve":
        import uvicorn
        uvicorn.run("mimir.app:create_app", factory=True, host=args.host, port=args.port,
                    reload=args.reload, proxy_headers=True, forwarded_allow_ips="127.0.0.1")
        return
    if args.cmd == "krea-worker":
        from .krea_worker import main as work
        work()
        return
    if args.cmd == "snippet":
        from .snippet import agent_snippet, user_snippet
        print(agent_snippet(args.project) if args.project else user_snippet(), end="")
        return
    asyncio.run(_admin(args))


async def _admin(args) -> None:
    from . import db
    from .config import settings
    from .service import Caller, MimirError, admin

    settings()
    # The command line acts with admin rights: whoever runs it can already
    # read the database credentials.
    root = Caller(client_id=None, name="cli", scopes=frozenset({"admin"}))  # type: ignore[arg-type]
    try:
        async with db.engine().begin() as conn:
            if args.cmd == "project":
                r = await admin.create_project(conn, root, args.slug, args.name or args.slug,
                                               group=args.group, description=args.description)
                print(f"created project {r['slug']}")
            elif args.cmd == "client":
                r, token = await admin.create_client(
                    conn, root, args.name, scopes=[x for x in args.scopes.split(",") if x],
                    default_project=args.default_project,
                    projects=[x for x in args.projects.split(",") if x])
                print(f"created client {r['name']} ({', '.join(r['scopes'])})")
                print(f"token (shown once): {token}")
            elif args.cmd == "clients":
                for r in await admin.list_clients(conn, root):
                    state = "revoked" if r["revoked_at"] else f"last seen {r['last_seen_at'] or 'never'}"
                    print(f"{r['name']:24} {r['token_prefix']}…  {','.join(r['scopes']):18} {state}")
    except MimirError as e:
        print(f"error: {e.message}", file=sys.stderr)
        raise SystemExit(1)
    finally:
        await db.dispose()


if __name__ == "__main__":
    main()
