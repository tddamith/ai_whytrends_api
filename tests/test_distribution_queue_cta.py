"""Publishing queue row actions: Post now and Retry (publish-now, idempotent per key)."""
from datetime import timedelta

from app.core.database import DIST_ACCOUNTS, DIST_SENDS
from tests.test_distribution_queue import T0, built, q, rows  # noqa: F401 - `q` is the fixture


def row(page, keyword):
    return next(r for r in rows(page) if r["keyword"] == keyword)


async def test_post_now_sends_this_post_only_and_keeps_every_other_slot(q):  # noqa: F811
    page = await built(q)
    first, second = row(page, "Kala Oya flood"), row(page, "Sam Altman")
    slots_before = {x["id"]: x["slot_at"] for x in rows(page)}
    res = await q("POST", f"/items/{second['id']}/publish-now", json={"key": "click-0001"})   # autopilot is paused: Post now still sends
    assert res.status_code == 200, res.text
    after = res.json()
    sent = row(after, "Sam Altman")
    assert sent["state"] == "posted" and all(s["status"] == "published" for s in sent["sends"]) and sent["sends"][0]["post_url"]
    assert [p[0] for p in q.fake.posts] == ["x"]                                            # only that post went out
    assert {x["id"]: x["slot_at"] for x in rows(after)} == slots_before                     # nobody moved
    assert row(after, "Kala Oya flood")["sends"][0]["status"] == "queued"
    assert first["id"] != second["id"]


async def test_post_now_is_idempotent_per_key_and_never_double_posts(q):  # noqa: F811
    r = row(await built(q), "Sam Altman")
    one = await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0002"})
    two = await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0002"})
    assert one.status_code == 200 and two.status_code == 200 and two.json()["repeat"] is True
    three = await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0003"})     # a new click once it is out
    assert three.status_code == 409 and "already out" in three.json()["detail"]
    assert len(q.fake.posts) == 1
    assert (await q("POST", f"/items/{r['id']}/publish-now", json={"key": "bad key!"})).status_code == 422


async def test_retry_sends_failed_posts_again_and_shows_the_error_until_then(q):  # noqa: F811
    r = row(await built(q), "Sam Altman")
    q.fake.x_status = 401                                                                    # X refuses: the send fails
    failed = row((await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0004"})).json(), "Sam Altman")
    assert failed["state"] == "failed" and "Access was withdrawn" in failed["sends"][0]["error"]
    await q.db[DIST_ACCOUNTS].update_one({"_id": "x_ww"}, {"$set": {"revoked": False}})      # the admin reconnected
    q.fake.x_status = 201
    retried = row((await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0005"})).json(), "Sam Altman")
    assert retried["state"] == "posted" and retried["sends"][0]["error"] is None


async def test_post_now_needs_an_account(q):  # noqa: F811
    await q.db[DIST_ACCOUNTS].delete_many({})
    r = row(await built(q), "Kala Oya flood")
    res = await q("POST", f"/items/{r['id']}/publish-now", json={"key": "click-0006"})
    assert res.status_code == 409 and "No account" in res.json()["detail"]
    assert await q.db[DIST_SENDS].count_documents({}) == 0
