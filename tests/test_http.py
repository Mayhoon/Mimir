"""End to end: the real server in a subprocess, reached over HTTP the way
Claude Code and Cursor reach it, plus the web UI's guards."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

from conftest import ADMIN_TOKEN, ROOT


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(world):
    # Ollama configured but unreachable: the fallback path agents hit when the GPU box is down.
    yield from run_server(lambda port: {"PUBLIC_URL": f"http://localhost:{port}", "EMBED_PROVIDER": "ollama",
                                        "EMBED_BASE_URL": "http://127.0.0.1:9"})


def run_server(env):
    """Start the real server on a free port with env(port) on top of ours;
    yields its base URL on localhost."""
    port = _free_port()
    # A file, not a pipe: nobody reads while the tests run, and a full pipe
    # stops the server in the middle of a request.
    said = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "-m", "mimir.cli", "serve", "--port", str(port)], cwd=ROOT,
        env={**os.environ, **env(port)},
        stdout=said, stderr=subprocess.STDOUT,
    )
    base = f"http://localhost:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    else:
        proc.kill()
        proc.wait(10)
        said.seek(0)
        raise RuntimeError("server did not start:\n" + said.read())
    yield base
    proc.terminate()
    proc.wait(10)
    said.close()


def _data(result):
    if getattr(result, "structured_content", None) is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


async def test_mcp_requires_a_token(server):
    r = httpx.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    r = httpx.post(f"{server}/mcp", json={}, headers={"Authorization": "Bearer hm_wrong"})
    assert r.status_code == 401


async def test_mcp_round_trip(server, world):
    token = world["agent-b"]["token"]
    async with Client(f"{server}/mcp", auth=BearerAuth(token)) as c:
        names = {t.name for t in await c.list_tools()}
        assert names == {"get_briefing", "ask", "search", "recent_commits", "get_entry", "list_projects", "record_change",
                         "add_requirement", "add_reminder", "record_decision", "update_entry",
                         "set_status", "link_entries", "create_project",
                         "krea_add", "krea_queue", "krea_switch", "krea_cancel"}
        assert "get_briefing" in (c.instructions or "")

        brief = await c.call_tool("get_briefing", {"project": "mimir", "paths": ["src/x.py"], "task": "anything"})
        assert brief.content[0].text.startswith("# Briefing: mimir")
        res = await c.read_resource("mimir://projects/mimir/briefing")
        assert res[0].text.startswith("# Briefing: mimir")

        made = _data(await c.call_tool("record_decision", {
            "title": "Embeddings use Qwen3-Embedding-0.6B", "body": "Multilingual, 1024 dims.",
            "project": "mimir", "tags": ["embeddings"]}))
        assert made["author"] == "agent-b" and made["version"] == 1

        found = _data(await c.call_tool("search", {"query": "qwen3", "project": "mimir"}))
        assert found["hits"][0]["id"] == made["id"]
        assert found["semantic"] is False and found["semantic_note"]

        answer = _data(await c.call_tool("ask", {"question": "which embedding model, qwen3?", "project": "mimir"}))
        assert answer["found"] and answer["entries"][0]["id"] == made["id"] and answer["semantic"] is False
        nothing = _data(await c.call_tool("ask", {"question": "zzqx flurble", "project": "mimir"}))
        assert nothing["found"] is False and nothing["entries"] == []

        # Structured errors reach the agent with their code.
        res = await c.call_tool("update_entry", {"id": made["short_id"], "version": 7, "body": "x"},
                                raise_on_error=False)
        assert res.is_error and "version_conflict" in res.content[0].text

    # Another agent gets `forbidden` on update but may set status.
    async with Client(f"{server}/mcp", auth=BearerAuth(world["agent-a"]["token"])) as c:
        res = await c.call_tool("update_entry", {"id": made["id"], "version": 1, "body": "x"}, raise_on_error=False)
        assert res.is_error and "forbidden" in res.content[0].text
        done = _data(await c.call_tool("set_status", {"id": made["id"], "status": "superseded", "note": "replaced"}))
        assert done["status"] == "superseded"


async def test_web_login_and_guards(server):
    with httpx.Client(base_url=server, follow_redirects=False) as web:
        assert web.get("/entries").headers["location"] == "/login"
        assert web.post("/login", data={"token": "hm_nope"}).status_code == 401
        r = web.post("/login", data={"token": ADMIN_TOKEN})
        assert r.status_code == 303 and "mm_session" in r.headers["set-cookie"]
        assert "httponly" in r.headers["set-cookie"].lower()
        # Superseded in the test above, so only the closed/all views list it.
        assert "Embeddings use Qwen3" not in web.get("/entries?project=mimir").text
        page = web.get("/entries?project=mimir&state=all")
        assert page.status_code == 200 and "Embeddings use Qwen3" in page.text

        # The result count is the search's, not the tab total (they once shared a name).
        assert "1 result for" in web.get("/entries?q=qwen3&state=all").text

        # Create through the form, as the UI does.
        r = web.post("/entries", data={"kind": "reminder", "project": "mimir", "title": "From the UI",
                                       "body": "**bold**", "priority": "normal"},
                     headers={"HX-Request": "true", "Origin": server})
        assert r.status_code == 200 and "<strong>bold</strong>" in r.text and r.headers["hx-trigger"] == "entries-changed"

        # Raw HTML in a body is shown as text, never rendered.
        r = web.post("/preview", content="<script>alert(1)</script>", headers={"Origin": server})
        assert "<script>" not in r.text

        # Cross-site writes and foreign Host headers are refused.
        assert web.post("/entries", data={"title": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert web.get("/entries", headers={"Host": "evil.example"}).status_code == 403


async def test_report_endpoint(server, world):
    token = world["agent-a"]["token"]
    sha = "4" * 40
    log = f"\x1e{sha}\x1fMax\x1f2026-12-09T12:00:00+01:00\x1fTouch the README\x1f\n\nREADME.md\n"
    r = httpx.post(f"{server}/api/commits", content=log.encode(), headers={"X-Mimir-Project": "webshop"})
    assert r.status_code == 401
    h = {"Authorization": f"Bearer {token}", "X-Mimir-Project": "webshop", "X-Mimir-Repo": "shop"}
    r = httpx.post(f"{server}/api/commits", content=log.encode(), headers=h)
    assert r.status_code == 200 and r.json()["new"] == 1
    r = httpx.post(f"{server}/api/commits", json={"project": "webshop", "commits": [
        {"sha": "5" * 40, "committed_at": "2026-12-09T13:00:00Z", "files": ["a.py"]}]},
        headers={"Authorization": f"Bearer {token}"})
    assert r.json()["new"] == 1
    # A hook installed before the rename sends X-Hivemind-* headers.
    old = {"Authorization": f"Bearer {token}", "X-Hivemind-Project": "webshop", "X-Hivemind-Repo": "shop"}
    log7 = log.replace(sha, "7" * 40)
    r = httpx.post(f"{server}/api/commits", content=log7.encode(), headers=old)
    assert r.status_code == 200 and r.json()["project"] == "webshop" and r.json()["new"] == 1
    bad = httpx.post(f"{server}/api/commits", content=b"garbage\x1e1\x1f2", headers=h)
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_argument"

    hook = httpx.get(f"{server}/hooks/pre-push")
    assert hook.status_code == 200 and hook.text.startswith("#!/bin/sh") and "\r" not in hook.text


def _sh():
    """Git's own sh runs hooks; find it the way git would (Git for Windows ships one)."""
    if os.name != "nt":
        return shutil.which("sh")
    git = shutil.which("git")
    cand = Path(git).resolve().parents[1] / "bin" / "sh.exe" if git else None
    if cand and cand.exists():
        return str(cand)
    # From Git Bash, git resolves to mingw64/bin/git.exe and the shell is on PATH.
    return shutil.which("sh")


@pytest.mark.skipif(not shutil.which("git") or not _sh() or not shutil.which("curl"), reason="needs git, sh and curl")
async def test_the_hook_reports_a_real_push(server, world):
    from mimir import db
    from mimir.service import commits as commits_service

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    with tempfile.TemporaryDirectory() as tmp:
        remote, work = Path(tmp) / "remote.git", Path(tmp) / "work"
        git("init", "--bare", "-q", str(remote), cwd=tmp)
        git("clone", "-q", str(remote), str(work), cwd=tmp)
        for k, v in (("user.name", "Hook Test"), ("user.email", "hook@test.invalid"), ("mimir.url", server),
                     ("mimir.project", "mimir"), ("mimir.token", world["hm-only"]["token"]),
                     ("core.autocrlf", "false")):
            git("config", k, v, cwd=work)
        hook = work / ".git" / "hooks" / "pre-push"
        hook.write_bytes(httpx.get(f"{server}/hooks/pre-push").content)
        hook.chmod(0o755)

        (work / "src").mkdir()
        (work / "src" / "app.py").write_text("print(1)\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "First commit\n\nWith a body.", cwd=work)
        (work / "notes.md").write_text("n\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "Second commit", cwd=work)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=work)
        heads = git("log", "--format=%H", cwd=work).split()

        # A second push sends only the new commit.
        (work / "src" / "app.py").write_text("print(2)\n")
        git("commit", "-q", "-am", "Third commit", cwd=work)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=work)
        third = git("rev-parse", "HEAD", cwd=work)

    async with db.engine().connect() as conn:
        got = await commits_service.recent_commits(conn, world["hm-only"]["caller"], "mimir")
    by_sha = {c["full_sha"]: c for c in got}
    assert set(heads + [third]) <= set(by_sha)
    first = by_sha[heads[-1]]
    assert first["subject"] == "First commit" and first["files"] == ["src/app.py"]
    assert first["branch"] == "main" and first["repo"] == "work" and first["reported_by"] == "hm-only"
    assert by_sha[third]["files"] == ["src/app.py"]
