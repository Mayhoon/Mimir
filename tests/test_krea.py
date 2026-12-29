"""The Krea queue: the switch, who may change what, what a worker is given,
the page, and the worker itself with a stand-in for the generator."""

import sys
import threading
import time

import httpx
import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from sqlalchemy import text

from conftest import ADMIN_TOKEN
from mimir import db, krea_worker
from mimir.krea_worker import Worker, linked_folder, read_progress, safe
from mimir.service import Forbidden, InvalidArgument, NotFound, admin, briefing, krea
from test_http import _data, server  # noqa: F401  (the module-scoped server fixture)

P = [{"prompt": "a mossy stone"}]


@pytest_asyncio.fixture(autouse=True)
async def empty_queue(engine):
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM krea_jobs"))
        await c.execute(text("""UPDATE krea_queue SET running = false, stop_at = NULL, note = '', changed_by = NULL,
                                worker_host = NULL, worker_note = '', worker_out = NULL, worker_seen_at = NULL"""))


async def _admin(conn):
    return await admin.caller_by_token(conn, ADMIN_TOKEN)


async def test_nothing_is_given_out_until_started(conn, world):
    a = world["agent-a"]["caller"]
    with pytest.raises(InvalidArgument):        # nothing to draw
        await krea.start(conn, a)
    await krea.add(conn, a, "webshop", "stones", P)
    assert await krea.next_job(conn, a, "pc", claim=True) == {"running": False, "job": None}
    assert (await krea.start(conn, a))["running"]
    # A worker that finds the card in use only reports so.
    assert (await krea.next_job(conn, a, "pc", claim=False, note="waiting"))["job"] is None
    assert (await krea.state(conn, a))["worker"] | {"seen_at": None} == {
        "online": True, "host": "pc", "note": "waiting", "seen_at": None, "out": None}
    job = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    assert job["prompt"] == "a mossy stone" and job["status"] == "running"
    assert (await krea.next_job(conn, a, "pc2", claim=True))["job"] is None      # one at a time


async def test_order_and_the_queue_stops_when_empty(conn, world):
    a = world["agent-a"]["caller"]
    await krea.add(conn, a, "webshop", "b", [{"prompt": "1"}, {"prompt": "2"}])
    await krea.add(conn, a, "mimir", "b", [{"prompt": "0"}], priority="high")
    await krea.start(conn, a)
    seen = []
    for _ in range(3):
        j = (await krea.next_job(conn, a, "pc", claim=True))["job"]
        seen.append(j["prompt"])
        assert (await krea.finish(conn, a, j["id"], j["attempts"], "done", files=[f"C:/q/{j['prompt']}.png"],
                                  seconds=30))["accepted"]
    assert seen == ["0", "1", "2"]
    s = await krea.state(conn, a)
    assert not s["running"] and s["note"] == "Everything is drawn."
    # Prompts added later wait for the next start.
    await krea.add(conn, a, "webshop", "b", P)
    assert (await krea.next_job(conn, a, "pc", claim=True))["job"] is None
    text_ = await briefing.get_briefing(conn, a, "webshop")
    assert 'Krea batch "b": 2 drawn, 1 waiting · C:/q' in text_


async def test_place_folder_and_time_are_known_before_drawing(conn, world):
    a = world["agent-a"]["caller"]
    made = await krea.add(conn, a, "webshop", "Oak & Co", [{"prompt": "1"}, {"prompt": "2"}], count=2)
    assert made["folder"] is None                       # no worker yet: nobody knows where it draws
    await krea.next_job(conn, a, "pc", claim=False, out="C:/q")
    await krea.next_job(conn, a, "pc", claim=False)     # a worker that does not say changes nothing
    first = await krea.add(conn, a, "mimir", "b", [{"prompt": "0"}], priority="high")
    assert first["folder"] == "C:/q/mimir/b"
    jobs = await krea.jobs(conn, a)
    assert [(j["prompt"], j["position"]) for j in jobs] == [("0", 1), ("1", 2), ("2", 3)]
    assert all(j["minutes_before"] is None for j in jobs)       # nothing drawn yet to go by
    # One project's list says what comes before it in the others.
    assert [j["position"] for j in await krea.jobs(conn, a, project="webshop")] == [2, 3]
    assert jobs[1]["folder"] == "C:/q/webshop/oak-co"
    assert [b["batch"] for b in await krea.batches(conn, a)] == ["b", "Oak & Co"]
    await krea.start(conn, a)
    j = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    await krea.finish(conn, a, j["id"], j["attempts"], "done", files=["D:/old/mimir/b/0.png"], seconds=60)
    done, waits = (await krea.jobs(conn, a, status=["done"]))[0], await krea.jobs(conn, a, status=["queued"])
    assert done["position"] is None and done["folder"] == "D:/old/mimir/b"      # where it really is
    assert [(j["position"], j["minutes_before"]) for j in waits] == [(1, 0), (2, 2)]


async def test_each_picture_says_how_far_it_is(conn, world):
    a = world["agent-a"]["caller"]
    await krea.add(conn, a, "webshop", "b", [{"prompt": "x", "name": "Oak Log", "seed": 7}], count=3)

    async def look():
        (j,) = await krea.jobs(conn, a)
        return j, [p["state"] for p in krea.pictures(j)]
    j, states = await look()
    assert states == ["waiting"] * 3
    p = krea.pictures(j)[1]
    assert p["seed"] == 8 and p["file"] == f"oak-log_{j['short_id']}_02.png"
    await krea.start(conn, a)
    job = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    assert (await look())[1] == ["loading", "waiting", "waiting"]
    said = {"phase": "drawing", "remarks": ["low memory\0"], "pictures": [
        {"seed": 7, "step": 8, "steps": 8, "seconds": 30.5}, {"seed": 8, "step": 3, "steps": 8, "seconds": None}]}
    assert (await krea.beat(conn, a, job["id"], 1, said))["continue"]
    await krea.beat(conn, a, job["id"], 1)              # a beat without news keeps the last
    j, states = await look()
    assert states == ["painted", "drawing", "waiting"] and krea.pictures(j)[1]["step"] == 3
    assert j["progress"]["remarks"] == ["low memory"]
    # Nonsense is dropped, not stored and not an error.
    for bad in ("x", {"phase": 1, "pictures": "x"}, {"pictures": [1, {"step": float("nan"), "seed": "x"}] * 50}):
        assert (await krea.beat(conn, a, job["id"], 1, bad))["continue"]
        await look()
    await krea.stop(conn, a)
    assert (await look())[1] == ["waiting"] * 3         # it begins anew
    await krea.start(conn, a)
    await krea.next_job(conn, a, "pc", claim=True)
    assert (await look())[1] == ["loading", "waiting", "waiting"]
    await krea.finish(conn, a, job["id"], 2, "failed", error="no memory", progress=said)
    j, states = await look()
    assert states == ["failed"] * 3 and j["progress"]["remarks"] == ["low memory"]


async def test_stop_takes_the_job_back_at_once(conn, world):
    a = world["agent-a"]["caller"]
    await krea.add(conn, a, "webshop", "b", P)
    await krea.start(conn, a)
    j = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    assert (await krea.beat(conn, a, j["id"], j["attempts"]))["continue"]
    await krea.stop(conn, a)
    assert not (await krea.beat(conn, a, j["id"], j["attempts"]))["continue"]
    assert (await krea.state(conn, a))["queued"] == 1
    await krea.start(conn, a)
    again = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    assert again["id"] == j["id"] and again["attempts"] == 2
    # The first attempt reports late: ignored, the second goes on.
    assert not (await krea.finish(conn, a, j["id"], 1, "done"))["accepted"]
    assert (await krea.beat(conn, a, j["id"], 2))["continue"]


async def test_time_limit_and_a_lost_worker(conn, world):
    a = world["agent-a"]["caller"]
    await krea.add(conn, a, "webshop", "b", P)
    assert (await krea.start(conn, a, 30))["stop_at"]
    j = (await krea.next_job(conn, a, "pc", claim=True))["job"]
    await conn.execute(text("UPDATE krea_jobs SET beat_at = now() - interval '4 minutes'"))
    assert (await krea.next_job(conn, a, "pc", claim=True))["job"]["id"] == j["id"]
    await conn.execute(text("UPDATE krea_queue SET stop_at = now() - interval '1 second'"))
    # The picture begun in time is finished; the next is not begun.
    assert (await krea.beat(conn, a, j["id"], 2))["continue"]
    assert not (await krea.next_job(conn, a, "pc", claim=True))["running"]
    assert (await krea.state(conn, a))["note"] == "The time was up."


async def test_three_failures_in_a_row_stop_the_queue(engine, world):
    a = world["agent-a"]["caller"]
    # One transaction each: now() stands still within one.
    async with engine.begin() as c:
        await krea.add(c, a, "webshop", "b", [{"prompt": str(i)} for i in range(5)])
        await krea.start(c, a)
    for i in range(3):
        async with engine.begin() as c:
            j = (await krea.next_job(c, a, "pc", claim=True))["job"]
            await krea.finish(c, a, j["id"], j["attempts"], "failed", error="no model")
    async with engine.begin() as c:
        s = await krea.state(c, a)
        assert not s["running"] and "3 prompts in a row failed" in s["note"] and s["queued"] == 2
        assert (await krea.retry(c, a, project="webshop", batch="b"))["queued"] == 3


async def test_cancel_only_your_own(conn, world):
    a, b = world["agent-a"]["caller"], world["agent-b"]["caller"]
    made = await krea.add(conn, a, "webshop", "b", [{"prompt": "1"}, {"prompt": "2"}])
    with pytest.raises(Forbidden):
        await krea.cancel(conn, b, ids=made["ids"])
    with pytest.raises(InvalidArgument):
        await krea.cancel(conn, a)
    assert (await krea.cancel(conn, a, ids=made["ids"][:1]))["cancelled"] == 1
    with pytest.raises(NotFound):
        await krea.cancel(conn, a, ids=made["ids"][:1])
    assert (await krea.cancel(conn, await _admin(conn), project="webshop", batch="b"))["cancelled"] == 1


async def test_what_is_refused(conn, world):
    a = world["agent-a"]["caller"]
    for prompts, kw in ([], {}), ([{"prompt": " "}], {}), (P, {"width": 1000}), (P, {"height": 4096}), (P, {"count": 9}), \
            ([{"prompt": "x", "strength": 0.5}], {}), ([{"prompt": "x", "mask_image": "C:/m.png"}], {}), ([{"prompt": "x", "init_image": "C:/a.png", "strength": 2}], {}):
        with pytest.raises(InvalidArgument):
            await krea.add(conn, a, "webshop", "b", prompts, **kw)
    with pytest.raises(Forbidden):
        await krea.add(conn, world["reader"]["caller"], "webshop", "b", P)
    limited = world["hm-only"]["caller"]
    with pytest.raises(NotFound):
        await krea.add(conn, limited, "webshop", "b", P)
    with pytest.raises(Forbidden):              # a worker draws for every project
        await krea.next_job(conn, limited, "pc", claim=True)
    await krea.add(conn, a, "webshop", "b", P)
    assert await krea.jobs(conn, limited) == [] and await krea.batches(conn, limited) == []


async def test_agents_use_it_over_mcp(server, world):
    async with Client(f"{server}/mcp", auth=BearerAuth(world["agent-a"]["token"])) as c:
        made = _data(await c.call_tool("krea_add", {"project": "webshop", "batch": "blocks", "prompts": [
            {"prompt": "stone", "name": "stone"}, {"prompt": "dirt", "init_image": "C:/dirt.png", "mask_image": "C:/mask.png", "strength": 0.3}]}))
        assert made["added"] == 2 and not made["running"]
        assert _data(await c.call_tool("krea_switch", {"action": "start", "minutes": 60}))["running"]
        q = _data(await c.call_tool("krea_queue", {"project": "webshop"}))
        assert q["batches"][0]["waiting"] == 2 and [j["name"] for j in q["jobs"]] == ["stone", "picture-002"]
        assert [j["mask_image"] for j in q["jobs"]] == [None, "C:/mask.png"]
        assert not _data(await c.call_tool("krea_switch", {"action": "stop"}))["running"]
        assert _data(await c.call_tool("krea_cancel", {"project": "webshop", "batch": "blocks"}))["cancelled"] == 2


async def test_the_page(server, engine, world):
    with httpx.Client(base_url=server, follow_redirects=True) as c:
        assert "/login" in str(c.get("/krea").url)
        c.post("/login", data={"token": ADMIN_TOKEN})
        assert "No worker has connected yet" in c.get("/krea").text
        r = c.post("/krea/start", data={"back": ""})
        assert "the queue is empty" in r.text
        form = {"project": "webshop", "batch": "tiles", "size": "512x512", "count": "2", "back": "webshop"}
        r = c.post("/krea/add", data={**form, "prompts": "red <b>tile</b>\n\nblue tile\n"})
        assert "red &lt;b&gt;tile&lt;/b&gt;" in r.text and "4 pictures left" in r.text
        r = c.post("/krea/add", data={**form, "size": "5x5", "prompts": "keep me"})
        assert "width must be" in r.text and "keep me</textarea>" in r.text
        r = c.post("/krea/start", data={"minutes": "60", "back": "webshop"})
        assert "Started" in r.text and "project=webshop" in str(r.url)
        assert "Stopped" in c.post("/krea/stop", data={}).text
        assert c.get("/krea/live?project=webshop").text.lstrip().startswith("<div")
        r = c.post("/krea/cancel", data={"project": "webshop", "batch": "tiles"})
        assert "0 pictures left" in r.text


async def test_the_page_opens_folders(server, engine, world):
    a = world["agent-a"]["caller"]
    async with engine.begin() as c:
        await krea.add(c, a, "webshop", "Oak & Co", P)
        await krea.add(c, a, "webshop", "not drawn", P)
        await krea.start(c, a)
        j = (await krea.next_job(c, a, "pc", claim=True))["job"]
        await krea.finish(c, a, j["id"], j["attempts"], "done", files=["C:/q/webshop/oak-co/x.png"], seconds=1)
    with httpx.Client(base_url=server, follow_redirects=True) as c:
        c.post("/login", data={"token": ADMIN_TOKEN})
        page = c.get("/krea?project=webshop").text
        assert 'href="mimir-krea:webshop"' in page and 'href="mimir-krea:webshop/Oak%20%26%20Co"' in page
        assert "mimir-krea:webshop/not" not in page         # there is no folder yet
        assert 'href="mimir-krea:"' in c.get("/krea").text


async def test_the_page_shows_the_queue(server, engine, world):
    a = world["agent-a"]["caller"]
    async with engine.begin() as c:
        await krea.next_job(c, a, "pc", claim=False, out="C:/q")
        await krea.add(c, a, "webshop", "Oak & Co", [{"prompt": f"plank <{i}>", "name": f"p{i}"} for i in range(60)])
        await krea.add(c, a, "mimir", "logo", [{"prompt": "a well", "name": "well"}], count=2, priority="high")
    with httpx.Client(base_url=server, follow_redirects=True) as c:
        c.post("/login", data={"token": ADMIN_TOKEN})
        page = c.get("/krea").text
        assert page.index("a well") < page.index("plank &lt;0&gt;") < page.index("plank &lt;1&gt;")
        assert "C:/q/webshop/oak-co" in page and "Drawing now" not in page
        assert "the first 50 of 61" in page and "#50" in page and "#51" not in page
        assert "#61" in c.get("/krea?all=1").text
        only = c.get("/krea", params={"project": "webshop", "batch": "Oak & Co"}).text
        assert "#61" in only and "a well" not in only and "batch=Oak+%26+Co" in only     # the refresh keeps it
        async with engine.begin() as conn:
            await krea.start(conn, a)
            j = (await krea.next_job(conn, a, "pc", claim=True))["job"]
            await krea.beat(conn, a, j["id"], 1, {"phase": "drawing", "remarks": ["odd <thing>"], "pictures": [
                {"seed": 1, "step": 5, "steps": 8, "seconds": None}]})
        # Also on another project's page: it is what that one waits for.
        live = c.get("/krea/live?project=webshop").text
        assert "Drawing now" in live and "step 5 of 8" in live and "Krea says: odd &lt;thing&gt;" in live
        r = c.post("/krea/cancel", data={"back": "webshop", "back_batch": "Oak & Co", "project": "webshop", "batch": "Oak & Co"})
        assert "batch=Oak" in str(r.url) and "cancelled" in r.text


def test_the_api_needs_a_token(server):
    with httpx.Client(base_url=f"{server}/api/krea") as c:
        assert c.post("/next", json={}).status_code == 401
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        assert c.post("/next", json={"host": "pc"}).json() == {"running": False, "job": None}
        assert c.post("/beat", json={}).status_code == 400
        assert c.post("/beat", json={"id": "x", "attempt": 1}).status_code == 400
        assert c.post("/what", json={}).status_code == 404


LOG = """[I] loading diffusion model from 'x.gguf' --- diffusion_engine.cpp:692
[W] no vision weights detected, vision disabled --- llm.hpp:448
  |#####   | 303/430 - 406.43MB/s\x1b[K\r  |########| 430/430 - 416.15MB/s\x1b[K
[I] generating image: 1/2 - seed 5 --- image.cpp:920
[W] something odd --- a.cpp:1
[W] something odd --- a.cpp:1
  |======> | 1/8 -  17.24s/it - ETA 02:00\x1b[K\r  |========| 8/8 -   1.20it/s\x1b[K
[I] sampling completed, taking 30.76s --- image.cpp:953
[I] generating image: 2/2 - seed 6 --- image.cpp:920
  |#####   | 3/4 - 406.43MB/s\x1b[K
  |======> | 2/8 -   2.36s/it - ETA 00:49\x1b[K"""


def test_reading_the_generators_log():
    assert read_progress("") == {"phase": "loading", "pictures": [], "remarks": []}
    assert read_progress(LOG) == {"phase": "drawing", "remarks": ["something odd"], "pictures": [
        {"seed": 5, "step": 8, "steps": 8, "seconds": 30.76}, {"seed": 6, "step": 2, "steps": 8, "seconds": None}]}
    assert read_progress(LOG + "\n[I] decoding 2 latents --- image.cpp:605")["phase"] == "saving"


def test_names_are_plain_names():
    assert safe("../../Windows/x y") == "windows-x-y"
    assert safe("CON") == "con_" and safe("...") == "x"


def test_a_link_opens_only_folders_of_the_queue(tmp_path):
    out = tmp_path / "queue"
    batch = out / "webshop" / "oak-co"
    batch.mkdir(parents=True)
    (tmp_path / "x").mkdir()
    for link, folder in (("webshop/Oak%20%26%20Co", batch), ("webshop/oak/co", batch), ("webshop", out / "webshop"),
                         ("//webshop/", out / "webshop"), ("webshop/not drawn", out / "webshop"), ("", out), ("nothing/oak-co", out),
                         ("../x", out), ("..%2Fx", out), ("..\\x", out), ("C:/Windows", out), ("webshop/../../x", out / "webshop")):
        assert linked_folder("mimir-krea:" + link, out) == folder, link


@pytest.fixture
def worker(server, world, tmp_path, monkeypatch):
    """The real worker, drawing with a script that writes the files it is told to."""
    monkeypatch.setattr(krea_worker, "in_the_way", lambda: "")
    monkeypatch.setattr(krea_worker, "keep_awake", lambda on: None)
    monkeypatch.setattr(krea_worker, "BEAT_EVERY", 0.5)
    monkeypatch.setattr(krea_worker, "NO_WINDOW", 0)
    client = httpx.Client(base_url=server, headers={"Authorization": f"Bearer {world['agent-b']['token']}"})
    w = Worker(server, "", tmp_path, client=client)
    fake = ("import sys, time, pathlib\n"
            "p, n, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]\n"
            "if p == 'slow': time.sleep(60)\n"
            "if p == 'bad': sys.exit('out of memory')\n"
            "print('[I] generating image: 1/1 - seed 1 --- image.cpp:920')\n"
            "[pathlib.Path(out % i).write_bytes(b'png') for i in range(n)]\n")
    w.command = lambda job, target: [sys.executable, "-c", fake, job["prompt"], str(job["count"]), str(target / "%02d.png")]
    yield w
    client.close()


async def _queue(world, prompts, **kw):
    async with db.engine().begin() as c:
        await krea.add(c, world["agent-a"]["caller"], "webshop", "Block Textures", prompts, **kw)
        await krea.start(c, world["agent-a"]["caller"])


async def _jobs(world):
    async with db.engine().connect() as c:
        return await krea.jobs(c, world["agent-a"]["caller"])


async def test_the_worker_draws_and_reports(worker, world, tmp_path):
    await _queue(world, [{"prompt": "ok", "name": "Oak Log"}], count=2)
    worker.step()
    (j,) = await _jobs(world)
    assert j["status"] == "done" and len(j["files"]) == 2 and j["seconds"] is not None
    first = tmp_path / "queue/webshop/block-textures" / f"oak-log_{j['short_id']}_01.png"
    assert j["files"][0] == first.as_posix() and first.read_bytes() == b"png"
    # The page named the file before it was there.
    assert krea.pictures({**j, "files": []})[0]["file"] == first.name and j["folder"] == first.parent.as_posix()
    assert j["progress"]["pictures"][0]["seed"] == 1

    await _queue(world, [{"prompt": "bad"}])
    worker.step()
    j = next(x for x in await _jobs(world) if x["prompt"] == "bad")
    assert j["status"] == "failed" and "out of memory" in j["error"]
    await _queue(world, [{"prompt": "ok", "init_image": str(tmp_path / "gone.png")}])
    worker.step()
    assert any("no such picture" in (x["error"] or "") for x in await _jobs(world))
    (tmp_path / "start.png").write_bytes(b"png")
    await _queue(world, [{"prompt": "ok", "init_image": str(tmp_path / "start.png"), "mask_image": str(tmp_path / "no mask.png")}])
    worker.step()
    assert any("no mask.png" in (x["error"] or "") for x in await _jobs(world))
    assert not list((tmp_path / "queue/part").iterdir())


def test_the_generators_command(tmp_path):
    w = Worker("", "", tmp_path, client=object())
    job = {"prompt": "x", "pixel_lora": False, "width": 1024, "height": 1024, "seed": 1, "count": 1,
           "init_image": None, "mask_image": None, "strength": None}
    plain = w.command(job, tmp_path)
    assert not {"-i", "--mask", "--vae-tiling"} & set(plain)
    cmd = w.command({**job, "init_image": "a.png", "mask_image": "m.png", "strength": 1.0, "width": 2048, "height": 1920}, tmp_path)
    assert cmd[cmd.index("--mask") + 1] == "m.png" and cmd[cmd.index("--strength") + 1] == "1.0" and "--vae-tiling" in cmd


async def test_stop_ends_the_generator(worker, world, tmp_path):
    await _queue(world, [{"prompt": "slow"}])
    t = threading.Thread(target=worker.step)
    began = time.monotonic()
    t.start()
    while not any(j["status"] == "running" for j in await _jobs(world)):
        assert time.monotonic() - began < 10
        time.sleep(0.1)
    async with db.engine().begin() as c:
        await krea.stop(c, world["agent-a"]["caller"])
    t.join(10)
    assert not t.is_alive() and time.monotonic() - began < 20
    (j,) = await _jobs(world)
    assert j["status"] == "queued" and not j["files"]


BUSY = '"sd-cli.exe","12","Console"'


def test_when_the_card_is_free(monkeypatch):
    tasks, gpu, clock = [""], [(10000, 3)], [1000.0]
    monkeypatch.setattr(krea_worker, "_output", lambda *cmd: tasks[0])
    monkeypatch.setattr(krea_worker, "_gpu", lambda: gpu[0])
    monkeypatch.setattr(krea_worker, "_others_seen", None)
    monkeypatch.setattr(krea_worker, "_looked", None)
    monkeypatch.setattr(krea_worker.time, "monotonic", lambda: clock[0])
    looks = iter(["", "", BUSY])         # started in a gap: the next picture begins 6 s later
    monkeypatch.setattr(krea_worker.time, "sleep", lambda s: tasks.__setitem__(0, next(looks, "")))
    assert "someone else" in krea_worker.in_the_way()
    monkeypatch.setattr(krea_worker, "_others_seen", None)
    monkeypatch.setattr(krea_worker.time, "sleep", lambda s: None)
    tasks[0] = ""
    assert krea_worker.in_the_way() == ""
    tasks[0] = BUSY
    assert "someone else" in krea_worker.in_the_way()
    tasks[0] = ""                       # the gap before their next picture
    clock[0] += 30
    assert "a moment ago" in krea_worker.in_the_way()
    clock[0] += 120
    assert krea_worker.in_the_way() == ""
    gpu[0] = (4000, 3)
    assert "in use" in krea_worker.in_the_way()
    gpu[0] = (10000, 97)
    assert "busy" in krea_worker.in_the_way()


async def test_the_worker_waits_while_the_card_is_in_use(worker, world, monkeypatch):
    await _queue(world, [{"prompt": "ok"}])
    monkeypatch.setattr(krea_worker, "in_the_way", lambda: "waiting, a game")
    worker.step()
    (j,) = await _jobs(world)
    assert j["status"] == "queued"
    async with db.engine().connect() as c:
        assert (await krea.state(c, world["agent-a"]["caller"]))["worker"]["note"] == "waiting, a game"
