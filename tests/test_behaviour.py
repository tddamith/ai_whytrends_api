from datetime import timedelta

from app.core.database import API_KEYS, SEO_ARTICLES, VISITOR_EVENTS, utcnow
from app.modules.auth.service import generate_key, hash_key

ANN, BOB = "visitor-ann-00000001", "visitor-bob-00000002"
URL = "/api/v1/behaviour"


async def headers(db, *scopes):
    raw = generate_key()
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key(raw), "scopes": list(scopes), "revoked": False})
    return {"X-API-Key": raw}


async def test_profile_says_what_each_visitor_likes(tclient):
    db = tclient.db
    h = await headers(db, "behaviour:write", "behaviour:read")
    await db[SEO_ARTICLES].insert_one({"_id": "a1", "slug": "cup-final", "geo": "GB", "publication": {"state": "published"},
                                       "live": {"slug": "cup-final", "content": {"category_slug": "sport", "primary_keyword": "cup final", "tags": ["football"]}}})
    events = [{"visitor_id": ANN, "type": "read", "key": "cup-final", "seconds": 90},
              {"visitor_id": ANN, "type": "view", "key": "rate-cut", "category": "money", "country": "us"},
              {"visitor_id": ANN, "type": "search", "query": "Football  me@example.com +94 77 123 4567"},
              {"visitor_id": BOB, "type": "share", "key": "rate-cut", "category": "money"}]
    r = await tclient.post(f"{URL}/events", json={"events": events}, headers=h)
    assert r.status_code == 202 and r.json() == {"accepted": 4}

    ann = (await tclient.get(f"{URL}/visitors/{ANN}", headers=h)).json()
    assert [c["name"] for c in ann["likes"]["categories"]] == ["sport", "money"]   # a long read beats one view
    assert ann["likes"]["categories"][0]["share"] == 0.667
    assert ann["likes"]["countries"][0]["name"] == "GB"                            # filled in from the article
    assert ann["likes"]["tags"][0]["name"] == "football" and ann["likes"]["topics"][0]["name"] == "cup final"
    assert ann["likes"]["searches"][0]["name"] == "football"                       # email and phone removed
    b = ann["behaviour"]
    assert b["loyalty"] == "new" and b["visits"] == 1 and b["articles_seen"] == 2 and b["average_read_seconds"] == 90

    bob = (await tclient.get(f"{URL}/visitors/{BOB}", headers=h)).json()
    assert [c["name"] for c in bob["likes"]["categories"]] == ["money"]

    listed = (await tclient.get(f"{URL}/visitors", headers=h)).json()
    assert listed["total"] == 2 and {i["visitor_id"]: i["events"] for i in listed["items"]} == {ANN: 3, BOB: 1}


async def test_recent_interest_counts_more_and_return_visits_are_seen(tclient):
    db = tclient.db
    h = await headers(db, "behaviour:read")
    old = utcnow() - timedelta(days=60)
    base = {"visitor_id": ANN, "type": "view", "key": "x", "tags": []}
    await db[VISITOR_EVENTS].insert_many([{**base, "category": "sport", "at": old}, {**base, "category": "sport", "at": old},
                                          {**base, "category": "tech", "at": utcnow()}])
    p = (await tclient.get(f"{URL}/visitors/{ANN}", headers=h)).json()
    assert [c["name"] for c in p["likes"]["categories"]] == ["tech", "sport"]
    assert p["behaviour"]["loyalty"] == "returning" and p["behaviour"]["visits"] == 2


async def test_scopes_validation_and_erasing(tclient):
    db = tclient.db
    writer, reader = await headers(db, "behaviour:write"), await headers(db, "behaviour:read")
    ok = {"events": [{"visitor_id": ANN, "type": "view", "key": "x"}]}
    assert (await tclient.post(f"{URL}/events", json=ok)).status_code == 401
    assert (await tclient.post(f"{URL}/events", json=ok, headers=reader)).status_code == 403
    assert (await tclient.get(f"{URL}/visitors/{ANN}", headers=writer)).status_code == 403
    for bad in ({"visitor_id": "ann@example.com", "type": "view", "key": "x"}, {"visitor_id": ANN, "type": "view"},
                {"visitor_id": ANN, "type": "search"}, {"visitor_id": ANN, "type": "view", "key": "x", "ip": "1.2.3.4"}):
        assert (await tclient.post(f"{URL}/events", json={"events": [bad]}, headers=writer)).status_code == 422
    assert (await tclient.post(f"{URL}/events", json=ok, headers=writer)).status_code == 202
    assert (await tclient.delete(f"{URL}/visitors/{ANN}", headers=reader)).json() == {"deleted": 1}
    assert (await tclient.get(f"{URL}/visitors/{ANN}", headers=reader)).status_code == 404
