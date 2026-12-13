"""Social distribution · Connected accounts API. Every platform is faked with an httpx MockTransport: no real network."""
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import API_KEYS, DIST_ACCOUNTS, DIST_OAUTH, utcnow
from app.modules.admin_auth import service as admin_auth
from app.modules.auth.service import hash_key
from app.modules.distribution import crypto, providers

URL = "/api/v1/distribution"
KEY = "wt_dist"


class FakePlatforms:
    """Answers like the real platforms. `calls` records (method, url) so tests can see what was sent."""

    def __init__(self):
        self.calls, self.x_name, self.x_status, self.revoked_tokens = [], "buzzwhy", 200, []
        self.li_expires = 60 * 86400

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, str(req.url)))
        u, form = req.url, parse_qs(req.content.decode()) if req.method == "POST" else {}
        host, path = u.host, u.path
        j = lambda data, status=200: httpx.Response(status, json=data)   # noqa: E731
        if host == "api.x.com" and path == "/2/oauth2/token":
            assert req.headers["Authorization"].startswith("Basic ")
            if form["grant_type"] == ["authorization_code"]:
                assert form["code_verifier"][0] and form["code"] == ["good-code"]
                return j({"access_token": "x-at-1", "refresh_token": "x-rt-1", "expires_in": 7200})
            return j({"access_token": "x-at-2", "refresh_token": "x-rt-2", "expires_in": 7200})
        if host == "api.x.com" and path == "/2/users/me":
            if self.x_status != 200:
                return j({"title": "Unauthorized"} if self.x_status == 401 else {"title": "busy"}, self.x_status)
            return j({"data": {"id": "42", "username": self.x_name, "name": "BuzzWhy"}})
        if host == "api.x.com" and path == "/2/oauth2/revoke":
            self.revoked_tokens.append(form["token"][0])
            return j({"revoked": True})
        if host == "graph.facebook.com" and path.endswith("/oauth/access_token"):
            if u.params.get("grant_type") == "fb_exchange_token":
                return j({"access_token": "fb-long", "expires_in": 5184000})
            return j({"access_token": "fb-short"})
        if host == "graph.facebook.com" and path.endswith("/me/accounts"):
            assert u.params["access_token"] == "fb-long"
            return j({"data": [
                {"id": "p1", "name": "BuzzWhy", "access_token": "page-1", "instagram_business_account": {"id": "ig1", "username": "getbuzzwhy"}},
                {"id": "p2", "name": "BuzzWhy Sri Lanka", "access_token": "page-2"}]})
        if host == "www.linkedin.com" and path == "/oauth/v2/accessToken":
            return j({"access_token": "li-at", "expires_in": self.li_expires})
        if host == "api.linkedin.com" and path == "/rest/organizationAcls":
            assert req.headers["LinkedIn-Version"]
            return j({"elements": [{"organization": "urn:li:organization:777", "role": "ADMINISTRATOR"}]})
        if host == "api.linkedin.com" and path == "/rest/organizations/777":
            return j({"localizedName": "BuzzWhy"})
        if host == "www.reddit.com" and path == "/api/v1/access_token":
            return j({"error": "invalid_grant"})          # Reddit answers 200 with an error body
        return j({"error": f"unexpected {req.method} {u}"}, 404)


@pytest.fixture
async def api(tclient, monkeypatch):
    s = get_settings()
    for name, value in {"admin_email": "owner@example.com", "admin_totp_secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "auth_secret": "a" * 32,
                        "auth_log_codes": True, "distribution_redirect_url": "https://site.test/dashboard/distribution/accounts/callback",
                        "distribution_token_key": "k" * 40, "meta_app_id": "meta-id", "meta_app_secret": "meta-secret",
                        "x_client_id": "eC1pZDoxOmNp", "x_client_secret": "x-secret", "linkedin_client_id": "li-id", "linkedin_client_secret": "li-secret",
                        "reddit_client_id": "rd-id", "reddit_client_secret": "rd-secret",
                        "pinterest_client_id": "", "pinterest_client_secret": ""}.items():
        monkeypatch.setattr(s, name, value)
    fake = FakePlatforms()
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(fake))
    db = tclient.db
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key(KEY), "scopes": ["distribution:accounts"]})
    await db[API_KEYS].insert_one({"name": "other", "key_hash": hash_key("wt_other"), "scopes": ["admin:auth"]})
    session = await admin_auth._issue(db, "session", 3600)

    async def call(method, path, session_token=None, **kw):
        headers = {"X-API-Key": KEY, "X-Admin-Session": session if session_token is None else session_token}
        return await tclient.request(method, URL + path, headers=headers, **kw)

    call.fake, call.db, call.client, call.session = fake, db, tclient, session
    return call


async def _connect(api, platform, workspace="Worldwide", code="good-code"):
    r = await api("POST", "/accounts/connect", json={"platform": platform, "workspace": workspace})
    assert r.status_code == 200 and r.json()["status"] == "ok", r.text
    state = parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]
    return await api("POST", "/oauth/callback", json={"state": state, "code": code})


# ------------------------------------------------------------------ access

async def test_needs_key_scope_and_admin_session(api):
    c = api.client
    assert (await c.get(URL + "/accounts")).status_code == 401
    assert (await c.get(URL + "/accounts", headers={"X-API-Key": "wt_other", "X-Admin-Session": api.session})).status_code == 403
    assert (await api("GET", "/accounts", session_token="")).status_code == 401
    assert (await api("GET", "/accounts", session_token="not-a-session")).status_code == 401
    assert (await api("GET", "/accounts")).status_code == 200


# ------------------------------------------------------------------ list + platforms

async def test_empty_list_shows_which_platforms_are_configured(api):
    body = (await api("GET", "/accounts")).json()
    assert body["accounts"] == []
    assert body["summary"] == {"total": 0, "connected": 0, "expiring": 0, "reconnect_needed": 0, "platforms_connected": 0, "platforms_total": 6}
    configured = {p["platform"]: p["configured"] for p in body["platforms"]}
    assert configured == {"facebook": True, "instagram": True, "x": True, "linkedin": True, "pinterest": False, "reddit": True}


async def test_unconfigured_platform_is_refused(api):
    body = (await api("POST", "/accounts/connect", json={"platform": "pinterest"})).json()
    assert body["status"] == "not_configured" and "Pinterest" in body["detail"]
    assert (await api("POST", "/accounts/connect", json={"platform": "myspace"})).status_code == 422


# ------------------------------------------------------------------ OAuth connect

async def test_x_connect_uses_pkce_and_stores_tokens_encrypted(api):
    r = await api("POST", "/accounts/connect", json={"platform": "x", "workspace": "Worldwide"})
    q = parse_qs(urlparse(r.json()["authorize_url"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"][0]
    assert q["redirect_uri"] == ["https://site.test/dashboard/distribution/accounts/callback"] and "offline.access" in q["scope"][0]
    done = (await api("POST", "/oauth/callback", json={"state": q["state"][0], "code": "good-code"})).json()
    assert done["status"] == "ok"
    (acct,) = done["accounts"]
    assert (acct["platform"], acct["name"], acct["kind"], acct["status"], acct["workspace"]) == ("x", "@buzzwhy", "X account", "connected", "Worldwide")
    row = await api.db[DIST_ACCOUNTS].find_one({"_id": acct["id"]})
    assert "x-at-1" not in json.dumps(row, default=str) and crypto.unseal(row["access_token"]) == "x-at-1"   # encrypted at rest
    assert "access_token" not in json.dumps(done)                                                               # never returned
    assert await api.db[DIST_OAUTH].count_documents({}) == 0                                                    # state used up


async def test_state_works_once_and_only_in_the_same_admin_session(api):
    r = await api("POST", "/accounts/connect", json={"platform": "x"})
    state = parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]
    other = await admin_auth._issue(api.db, "session", 3600)
    assert (await api("POST", "/oauth/callback", session_token=other, json={"state": state, "code": "good-code"})).json()["status"] == "expired"
    r = await api("POST", "/accounts/connect", json={"platform": "x"})
    state = parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]
    assert (await api("POST", "/oauth/callback", json={"state": state, "code": "good-code"})).json()["status"] == "ok"
    assert (await api("POST", "/oauth/callback", json={"state": state, "code": "good-code"})).json()["status"] == "expired"


async def test_expired_state_is_refused(api):
    r = await api("POST", "/accounts/connect", json={"platform": "x"})
    state = parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]
    await api.db[DIST_OAUTH].update_many({}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}})
    assert (await api("POST", "/oauth/callback", json={"state": state, "code": "good-code"})).json()["status"] == "expired"


async def test_admin_cancelling_on_the_platform_saves_nothing(api):
    r = await api("POST", "/accounts/connect", json={"platform": "x"})
    state = parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]
    body = (await api("POST", "/oauth/callback", json={"state": state, "error": "access_denied"})).json()
    assert body["status"] == "denied" and await api.db[DIST_ACCOUNTS].count_documents({}) == 0


async def test_facebook_adds_every_page_and_instagram_only_linked_business_accounts(api):
    fb = (await _connect(api, "facebook")).json()
    assert sorted(a["name"] for a in fb["accounts"]) == ["BuzzWhy", "BuzzWhy Sri Lanka"]
    assert {a["kind"] for a in fb["accounts"]} == {"Facebook Page"}
    ig = (await _connect(api, "instagram")).json()
    assert [(a["name"], a["kind"]) for a in ig["accounts"]] == [("@getbuzzwhy", "Instagram Business")]
    assert (await api("GET", "/accounts")).json()["summary"]["total"] == 3


async def test_platform_refusing_the_code_is_reported(api):
    body = (await _connect(api, "reddit")).json()
    assert body["status"] == "platform_error" and "invalid_grant" in body["detail"]
    assert await api.db[DIST_ACCOUNTS].count_documents({}) == 0


# ------------------------------------------------------------------ status, reconnect, sync

async def test_linkedin_token_ending_soon_shows_expiring_then_reconnect_needed(api):
    api.fake.li_expires = 3 * 86400 + 600
    acct = (await _connect(api, "linkedin")).json()["accounts"][0]
    assert (acct["name"], acct["status"], acct["expires_in_days"]) == ("BuzzWhy", "expiring", 3)
    summary = (await api("GET", "/accounts")).json()["summary"]
    assert (summary["connected"], summary["expiring"]) == (1, 1)
    await api.db[DIST_ACCOUNTS].update_one({"_id": acct["id"]}, {"$set": {"expires_at": utcnow() - timedelta(minutes=1)}})
    assert (await api("GET", "/accounts")).json()["accounts"][0]["status"] == "reconnect_needed"


async def test_reconnect_updates_the_same_account_and_keeps_its_workspace(api):
    first = (await _connect(api, "x", workspace="Sri Lanka")).json()["accounts"][0]
    r = (await api("POST", f"/accounts/{first['id']}/reconnect")).json()
    assert r["status"] == "ok" and r["platform"] == "x"
    state = parse_qs(urlparse(r["authorize_url"]).query)["state"][0]
    again = (await api("POST", "/oauth/callback", json={"state": state, "code": "good-code"})).json()
    assert again["reconnected"] is True and again["accounts"][0]["id"] == first["id"] and again["accounts"][0]["workspace"] == "Sri Lanka"
    assert await api.db[DIST_ACCOUNTS].count_documents({}) == 1


async def test_sync_refreshes_an_expiring_token_and_picks_up_a_new_name(api):
    acct = (await _connect(api, "x")).json()["accounts"][0]
    await api.db[DIST_ACCOUNTS].update_one({"_id": acct["id"]}, {"$set": {"expires_at": utcnow() + timedelta(minutes=5)}})
    api.fake.x_name = "buzzwhy_news"
    body = (await api("POST", f"/accounts/{acct['id']}/sync")).json()
    assert body["result"] == "ok" and body["account"]["name"] == "@buzzwhy_news"
    row = await api.db[DIST_ACCOUNTS].find_one({"_id": acct["id"]})
    assert (crypto.unseal(row["access_token"]), crypto.unseal(row["refresh_token"])) == ("x-at-2", "x-rt-2")


async def test_sync_marks_revoked_access_and_keeps_account_when_platform_is_down(api):
    acct = (await _connect(api, "x")).json()["accounts"][0]
    api.fake.x_status = 503
    body = (await api("POST", f"/accounts/{acct['id']}/sync")).json()
    assert body["result"] == "platform_error" and body["account"]["status"] == "connected" and body["account"]["last_error"]
    api.fake.x_status = 401
    body = (await api("POST", f"/accounts/{acct['id']}/sync")).json()
    assert body["result"] == "reconnect_needed" and body["account"]["status"] == "reconnect_needed"
    api.fake.x_status = 200
    assert (await api("POST", f"/accounts/{acct['id']}/sync")).json()["account"]["status"] == "connected"


# ------------------------------------------------------------------ workspace + disconnect

async def test_rename_workspace(api):
    acct = (await _connect(api, "x")).json()["accounts"][0]
    assert (await api("PATCH", f"/accounts/{acct['id']}", json={"workspace": "USA"})).json()["workspace"] == "USA"
    assert (await api("PATCH", f"/accounts/{acct['id']}", json={"workspace": ""})).status_code == 422


async def test_disconnect_revokes_at_the_platform_and_deletes(api):
    acct = (await _connect(api, "x")).json()["accounts"][0]
    body = (await api("DELETE", f"/accounts/{acct['id']}")).json()
    assert body == {"deleted": True, "revoked_at_platform": True} and api.fake.revoked_tokens == ["x-rt-1"]
    assert await api.db[DIST_ACCOUNTS].count_documents({}) == 0
    assert (await api("DELETE", f"/accounts/{acct['id']}")).status_code == 404


async def test_disconnect_where_the_platform_has_no_revoke_says_so(api):
    acct = (await _connect(api, "facebook")).json()["accounts"][0]
    assert (await api("DELETE", f"/accounts/{acct['id']}")).json() == {"deleted": True, "revoked_at_platform": False}


async def test_unknown_or_malformed_ids(api):
    assert (await api("POST", "/accounts/abc123/sync")).status_code == 404
    assert (await api("POST", "/accounts/not-hex!/sync")).status_code == 422


async def test_changed_token_key_means_reconnect_not_a_crash(api, monkeypatch):
    acct = (await _connect(api, "x")).json()["accounts"][0]
    monkeypatch.setattr(get_settings(), "distribution_token_key", "z" * 40)
    body = (await api("POST", f"/accounts/{acct['id']}/sync")).json()
    assert body["result"] == "reconnect_needed"


async def test_meta_sign_in_uses_the_login_for_business_configuration_when_set(api, monkeypatch):
    from app.core.config import get_settings
    from app.modules.distribution.providers import PROVIDERS
    s = get_settings()
    q = parse_qs(urlparse(PROVIDERS["facebook"].authorize_url("st", "ch")).query)
    assert q["scope"] == ["pages_show_list,pages_read_engagement,pages_manage_posts"] and "config_id" not in q
    monkeypatch.setattr(s, "meta_facebook_config_id", "cfg-fb")
    q = parse_qs(urlparse(PROVIDERS["facebook"].authorize_url("st", "ch")).query)
    assert q["config_id"] == ["cfg-fb"] and "scope" not in q and q["response_type"] == ["code"]
    assert parse_qs(urlparse(PROVIDERS["instagram"].authorize_url("st", "ch")).query)["config_id"] == ["cfg-fb"]   # falls back
    monkeypatch.setattr(s, "meta_instagram_config_id", "cfg-ig")
    assert parse_qs(urlparse(PROVIDERS["instagram"].authorize_url("st", "ch")).query)["config_id"] == ["cfg-ig"]


async def test_x_api_key_in_place_of_the_oauth2_client_id_is_explained_not_sent_to_x(api, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "x_client_id", "Qx7" + "A" * 22)   # 25 chars, API Key shape
    r = (await api("POST", "/accounts/connect", json={"platform": "x", "workspace": "Worldwide"})).json()
    assert r["status"] == "not_configured" and "not an OAuth 2.0 Client ID" in r["detail"] and not r.get("authorize_url")
