"""Settings from the environment. See .env.example for what each one does."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_network
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_url: str
    public_url: str
    secret_key: str
    bootstrap_admin_token: str | None
    # Web UI sign-in by Tailscale identity: the logins `tailscale serve` may
    # vouch for (empty = off), and the peers its requests can come from.
    tailscale_logins: frozenset[str] = frozenset()
    tailscale_proxies: tuple[IPv4Network | IPv6Network, ...] = ()

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).hostname or "localhost"


# Where a request proxied by `tailscale serve` comes from: loopback when Mímir
# runs on the host, the Docker bridge gateway when it runs in Compose, or the
# tailnet address when uvicorn has applied the proxy's X-Forwarded-For.
DEFAULT_TAILSCALE_PROXIES = "127.0.0.0/8,::1/128,172.16.0.0/12,100.64.0.0/10,fd7a:115c:a1e0::/48"


def _csv(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def _load_dotenv(path: str = ".env") -> None:
    """Fill unset variables from .env, for running outside Compose. Compose
    passes the same file itself, so this is a no-op in the container."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def database_url() -> str:
    _load_dotenv()
    url = os.environ.get("DATABASE_URL")
    if not url and os.environ.get("POSTGRES_PASSWORD"):
        # Outside Compose: the db container publishes 5432 on localhost.
        url = f"postgresql+asyncpg://hivemind:{os.environ['POSTGRES_PASSWORD']}@localhost:5432/hivemind"
        os.environ["DATABASE_URL"] = url
    if not url:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    return url


@lru_cache
def settings() -> Settings:
    url = database_url()
    secret = os.environ.get("SECRET_KEY", "")
    if len(secret) < 32:
        raise SystemExit("SECRET_KEY must be at least 32 characters (see .env.example)")
    return Settings(
        database_url=url,
        public_url=os.environ.get("PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        secret_key=secret,
        bootstrap_admin_token=os.environ.get("BOOTSTRAP_ADMIN_TOKEN") or None,
        tailscale_logins=frozenset(x.lower() for x in _csv(os.environ.get("TAILSCALE_LOGINS", ""))),
        tailscale_proxies=tuple(ip_network(x, strict=False) for x in
                                _csv(os.environ.get("TAILSCALE_PROXY_IPS") or DEFAULT_TAILSCALE_PROXIES)),
    )
