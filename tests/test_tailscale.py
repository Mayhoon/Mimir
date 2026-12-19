"""Web UI sign-in by Tailscale identity: the login `tailscale serve` puts in
Tailscale-User-Login signs an allow-listed person in without a token."""

from ipaddress import ip_network

import httpx
import pytest
from sqlalchemy import text

from mimir.config import DEFAULT_TAILSCALE_PROXIES, Settings
from mimir.web import build_web
from test_http import run_server

LOGINS = "Max@Example.com, other@example.com, revoked@example.com"


@pytest.fixture(scope="module")
def ts_server(world):
    # Served under a tailnet-like name, as `tailscale serve` forwards it.
    yield from run_server(lambda port: {"PUBLIC_URL": f"http://mimir.test:{port}", "TAILSCALE_LOGINS": LOGINS,
                                        "EMBED_PROVIDER": "none"})


def _browser(base, login=None, host="mimir.test"):
    headers = {"Host": f"{host}:{base.rsplit(':', 1)[1]}"}
    if login:
        headers["Tailscale-User-Login"] = login
    return httpx.Client(base_url=base, headers=headers, follow_redirects=False)


def _signed_in(c) -> bool:
    r = c.get("/overview")
    return r.status_code == 200


async def test_an_allowed_login_signs_in_without_a_token(ts_server, conn):
    with _browser(ts_server, "max@example.com") as c:
        r = c.get("/overview")
        assert r.status_code == 200 and "tailscale:max@example.com" in r.text
    row = (await conn.execute(text("SELECT scopes FROM clients WHERE name = 'tailscale:max@example.com'"))).first()
    assert row is not None and "admin" in row[0]


def test_others_still_need_a_token(ts_server):
    for login, host in (("stranger@example.com", "mimir.test"), (None, "mimir.test"),
                        # Not through serve: addressed to localhost, so the header is not believed.
                        ("max@example.com", "localhost")):
        with _browser(ts_server, login, host) as c:
            r = c.get("/overview")
            assert r.status_code == 303 and r.headers["location"] == "/login", (login, host)
            assert "Continue as" not in c.get("/login").text


def test_the_session_follows_the_tailscale_login(ts_server):
    with _browser(ts_server, "max@example.com") as c:
        assert _signed_in(c)
        c.headers["Tailscale-User-Login"] = "other@example.com"
        r = c.get("/overview")
        assert r.status_code == 200 and "tailscale:other@example.com" in r.text
        # The cookie alone, without the identity it was made for, is worth nothing.
        del c.headers["Tailscale-User-Login"]
        assert c.get("/overview").status_code == 303


def test_no_sign_in_on_unsafe_requests(ts_server):
    # A cross-site POST arrives without the SameSite=strict cookie; it must not act.
    with _browser(ts_server, "max@example.com") as c:
        r = c.post("/overview/add", data={"kind": "reminder", "title": "Should not exist"})
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_sign_out_then_continue(ts_server):
    with _browser(ts_server, "max@example.com") as c:
        assert _signed_in(c)
        c.post("/logout")
        assert c.get("/overview").status_code == 303
        page = c.get("/login").text
        assert "Continue as max@example.com" in page
        r = c.post("/login", data={"via": "tailscale"})
        assert r.status_code == 303 and r.headers["location"] == "/"
        assert _signed_in(c)


async def test_revoking_the_client_locks_the_login_out(ts_server, engine):
    with _browser(ts_server, "revoked@example.com") as c:
        assert _signed_in(c)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE clients SET revoked_at = now() WHERE name = 'tailscale:revoked@example.com'"))
        assert c.get("/overview").status_code == 303
        r = c.post("/login", data={"via": "tailscale"})
        assert r.status_code == 401 and "revoked" in r.text
        assert c.get("/overview").status_code == 303   # and it is not made again


@pytest.mark.parametrize("peer,signed_in", [("172.18.0.1", True),     # Docker's bridge gateway
                                            ("192.168.0.50", False)])  # anywhere else on the LAN
async def test_only_requests_from_the_proxy_are_believed(engine, world, peer, signed_in):
    s = Settings(database_url="unused", public_url="https://mimir.test", secret_key="x" * 32,
                 bootstrap_admin_token=None, tailscale_logins=frozenset({"max@example.com"}),
                 tailscale_proxies=tuple(ip_network(n) for n in DEFAULT_TAILSCALE_PROXIES.split(",")))
    app = build_web(s, ["mimir.test"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 40000)),
                                 base_url="https://mimir.test",
                                 headers={"Tailscale-User-Login": "max@example.com"}) as c:
        r = await c.get("/overview")
    assert (r.status_code == 200) is signed_in
