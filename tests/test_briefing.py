"""Milestone 2: get_briefing, due and snooze logic, path globs."""

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from conftest import ROOT_CALLER
from mimir.service import InvalidArgument, admin, briefing, entries
from mimir.service.briefing import path_candidates


def day(n: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=n)).isoformat()


@pytest_asyncio.fixture(scope="module")
async def shop(engine, world):
    """A project of its own, so other tests' entries don't leak in."""
    a = world["agent-a"]["caller"]
    async with engine.begin() as conn:
        await admin.create_project(conn, ROOT_CALLER, "shop", "Shop")
        mk = lambda kind, **kw: entries.create_entry(conn, a, kind, project=kw.pop("project", "shop"),
                                                     use_default_project=False, **kw)
        ids = {}
        ids["rule_normal"] = (await mk("decision", title="Prices are stored in cents", body="Never floats."))["id"]
        ids["rule_high"] = (await mk("decision", title="All stock writes go through Kafka", body="No direct DB writes.",
                                     priority="high"))["id"]
        ids["req"] = (await mk("requirement", title="Refunds within 14 days", body="EU rule.", due_at=day(20)))["id"]
        ids["rem_nodue"] = (await mk("reminder", title="Clean up the feature flags"))["id"]
        ids["rem_overdue"] = (await mk("reminder", title="Renew the TLS cert", due_at=day(-2)))["id"]
        ids["rem_soon"] = (await mk("reminder", title="Rotate API keys", due_at=day(2)))["id"]
        ids["rem_later"] = (await mk("reminder", title="Plan Q3 migration", due_at=day(30)))["id"]
        ids["rem_path"] = (await mk("reminder", title="Migrate the stock schema before touching StockService",
                                    due_at=day(40), paths=["src/stock/**"]))["id"]
        ids["rem_global"] = (await mk("reminder", title="Global: never commit .env files", project=None))["id"]
        ids["change"] = (await mk("change", title="Split the checkout controller", body="Was 2,000 lines.",
                                  paths=["src/checkout/**"]))["id"]
        ids["old_change"] = (await mk("change", title="Introduce the stock consumer", paths=["src/stock/**"]))["id"]
        ids["snoozed"] = (await mk("reminder", title="Snoozed and still asleep"))["id"]
        await entries.set_status(conn, a, ids["snoozed"], "snoozed", snoozed_until=day(5))
        ids["woke"] = (await mk("reminder", title="Snoozed and woken up"))["id"]
        await entries.set_status(conn, a, ids["woke"], "snoozed", snoozed_until=day(5))
        # Time passes: the snooze ends, the old change ages, a commit triggers a reminder.
        await conn.execute(text("UPDATE entries SET snoozed_until = now() - interval '1 hour' WHERE id = :i"),
                           {"i": ids["woke"]})
        await conn.execute(text("UPDATE entries SET created_at = now() - interval '30 days' WHERE id = :i"),
                           {"i": ids["old_change"]})
        ids["trig"] = (await mk("requirement", title="Inventory counts must never go negative"))["id"]
        await conn.execute(text("UPDATE entries SET triggered_at = now() WHERE id = :i"), {"i": ids["trig"]})
    return ids


def section(text_: str, title: str) -> str:
    start = text_.index(f"## {title}")
    nxt = text_.find("\n## ", start + 1)
    return text_[start: nxt if nxt != -1 else None]


async def test_parts_in_order(conn, world, shop):
    b = await briefing.get_briefing(conn, world["agent-a"]["caller"], "shop")
    order = [b.index(f"## {t}") for t in ("Triggered by a commit", "Rules", "Open requirements",
                                            "Due reminders", "Recent changes")]
    assert order == sorted(order)

    rules = section(b, "Rules")
    assert rules.index("All stock writes") < rules.index("Prices are stored")   # high first
    assert "No direct DB writes." in rules                                      # bodies included

    assert "Inventory counts must never go negative" in section(b, "Triggered by a commit")
    assert "Inventory counts" not in section(b, "Open requirements")

    due = section(b, "Due reminders")
    for t in ("Clean up the feature flags", "Renew the TLS cert", "Rotate API keys",
              "Global: never commit .env files", "Snoozed and woken up"):
        assert t in due, t
    for t in ("Plan Q3 migration", "Snoozed and still asleep", "Migrate the stock schema"):
        assert t not in b, t
    assert due.index("Renew the TLS cert") < due.index("Clean up")              # overdue first
    assert "OVERDUE" in due and "due soon" in due and "snooze ended" in due

    recent = section(b, "Recent changes")
    assert "Split the checkout controller" in recent and "Introduce the stock consumer" not in recent


async def test_path_matches(conn, world, shop):
    a = world["agent-a"]["caller"]
    b = await briefing.get_briefing(conn, a, "shop", paths=["src/stock/StockService.java"])
    paths = section(b, "Matching your paths")
    # A reminder due in 40 days is not "due", but it watches this path.
    assert "Migrate the stock schema before touching StockService" in paths
    assert "Introduce the stock consumer" in paths                          # history counts too
    assert paths.index("Migrate the stock schema") < paths.index("Introduce the stock consumer")

    # Absolute Windows paths still meet repo-relative globs.
    b2 = await briefing.get_briefing(conn, a, "shop", paths=[r"C:\code\shop\src\stock\StockService.java"])
    assert "Migrate the stock schema" in b2
    assert path_candidates("./src/a.py") == ["src/a.py"]
    assert "src/a.py" in path_candidates("/home/max/shop/src/a.py")

    # A recent change that matches a path is listed once, under the paths.
    b3 = await briefing.get_briefing(conn, a, "shop", paths=["src/checkout/Cart.java"])
    assert "Split the checkout controller" in section(b3, "Matching your paths")
    assert b3.count("Split the checkout controller") == 1

    # A rule that is already listed and also watches the path is pointed to, not repeated.
    await entries.create_entry(conn, a, "decision", title="Checkout code has no SQL", project="shop",
                               paths=["src/checkout/**"], use_default_project=False)
    b4 = await briefing.get_briefing(conn, a, "shop", paths=["src/checkout/Cart.java"])
    assert "Checkout code has no SQL" in section(b4, "Rules")
    assert "(listed above)" in section(b4, "Matching your paths")


async def test_task_matches(conn, world, shop):
    a = world["agent-a"]["caller"]
    old = await entries.create_entry(conn, a, "change", title="Checkout uses the new tax table", project="shop",
                                     use_default_project=False)
    await conn.execute(text("UPDATE entries SET created_at = now() - interval '60 days' WHERE id = :i"),
                       {"i": old["id"]})
    # A question: not every word matches, so the any-word fallback answers,
    # and common words like "how" and "the" must not drag in unrelated entries.
    b = await briefing.get_briefing(conn, a, "shop", task="how does the tax table work in checkout?")
    task = section(b, "Related to your task")
    assert "Checkout uses the new tax table" in task
    assert "Introduce the stock consumer" not in task
    assert "some of its words" in b

    # Entries listed above are not repeated as task matches.
    b2 = await briefing.get_briefing(conn, a, "shop", task="TLS cert renewal")
    assert b2.count("Renew the TLS cert") == 1


async def test_budget(conn, world, shop):
    a = world["agent-a"]["caller"]
    for n in range(40):
        await entries.create_entry(conn, a, "decision", title=f"Filler rule {n}: " + "y" * 90, body="x" * 600,
                                   project="shop", use_default_project=False)
    b = await briefing.get_briefing(conn, a, "shop", budget=3000)
    assert len(b) <= 3000
    assert "…and" in section(b, "Rules")
    # Later parts are not starved by a long list of rules.
    assert "Renew the TLS cert" in section(b, "Due reminders")
    big = await briefing.get_briefing(conn, a, "shop")
    assert len(big) <= briefing.DEFAULT_BUDGET
    assert "x" * 300 + "…" in big   # bodies are cut to 300 characters


async def test_guides(conn, world):
    a = world["agent-a"]["caller"]
    await admin.create_project(conn, ROOT_CALLER, "guided", "Guided")
    long = "Start here. " + "z" * 1500 + " THE END"
    mk = lambda **kw: entries.create_entry(conn, a, "decision", use_default_project=False, **kw)
    await mk(title="How to draw", body=long, project=None, tags=["guide", "krea", "picture"])
    await mk(title="Only tagged alike", body="q" * 900, project="guided", tags=["krea"])
    brief = lambda task, **kw: briefing.get_briefing(conn, a, "guided", task=task, **kw)

    b = await brief("Make a Picture, with KREA.")
    assert b.count("THE END") == 1 and "# Guide for this task: How to draw" in b
    assert b.index("THE END") < b.index("## Rules")
    assert "How to draw · global (listed above)" in section(b, "Rules")
    assert "q" * 301 not in b                       # an ordinary rule stays cut
    # It costs the rest of the briefing nothing.
    small = await brief("krea", budget=1000)
    assert "THE END" in small and "Only tagged alike" in section(small, "Rules")
    # Not named, or only inside another word: an excerpt like any rule.
    for task in ("Fix the login", "Fix the picturesque kreatin page", "Write a guide", None):
        b = await brief(task)
        assert "THE END" not in b and "How to draw" in section(b, "Rules")


async def test_snooze_rules(conn, world):
    a = world["agent-a"]["caller"]
    r = await entries.create_entry(conn, a, "reminder", title="Snooze me", use_default_project=False)
    with pytest.raises(InvalidArgument):
        await entries.set_status(conn, a, r["id"], "snoozed")
    with pytest.raises(InvalidArgument):
        await entries.set_status(conn, a, r["id"], "snoozed", snoozed_until=day(-1))
    s = await entries.set_status(conn, a, r["id"], "snoozed", snoozed_until=day(3))
    assert s["snoozed_until"]
    # A snooze that has ended doesn't block editing the title...
    await conn.execute(text("UPDATE entries SET snoozed_until = now() - interval '1 day' WHERE id = :i"), {"i": r["id"]})
    e = await entries.update_entry(conn, a, r["id"], s["version"], title="Snooze me, renamed", status="snoozed")
    assert e["title"] == "Snooze me, renamed"
    # ...and reopening clears it.
    o = await entries.set_status(conn, a, r["id"], "open")
    assert o["snoozed_until"] is None


async def test_needs_a_project(conn, world):
    # The reader client has no default project.
    with pytest.raises(InvalidArgument):
        await briefing.get_briefing(conn, world["reader"]["caller"])
