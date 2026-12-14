"""Official OAuth 2.0 per platform. BuzzWhy never sees a password: the admin signs in on the platform's own page,
the platform sends a one-time code to the website's callback page, and the API trades it for tokens here.

Each provider does: authorize_url, exchange (code -> user grant), discover (grant -> the accounts it can post to),
refresh (where the platform issues refresh tokens), check (is this account's token still accepted, and its current name), revoke,
and publish (one link post; `cannot_post` says up front when a post is impossible, e.g. Instagram without an image)."""
import base64
import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlparse

import httpx

from app.core.config import get_settings
from app.core.database import utcnow

_transport: Optional[httpx.AsyncBaseTransport] = None   # tests inject a mock
TIMEOUT = 15.0


class PlatformError(RuntimeError):
    """The platform failed or refused for a reason other than access being withdrawn (retry later)."""


class Revoked(PlatformError):
    """The token is no longer accepted (expired, revoked, password changed). The account must be reconnected."""


class NotReadable(PlatformError):
    """Facebook could not read the article page's title or picture (site down, deploying, slow). Posting now would show a bare
    "getbuzzwhy.com" card, which Facebook then keeps for that link: the send is tried again later instead."""


@dataclass
class Grant:
    access_token: str
    refresh_token: Optional[str] = None
    expires_at: Optional[datetime] = None
    refresh_expires_at: Optional[datetime] = None


@dataclass
class Post:
    headline: str
    url: str                          # article link with this platform's tracking parameters
    image_url: Optional[str] = None
    keyword: Optional[str] = None     # the trending search this story explains: opens the caption and becomes a hashtag
    custom: Optional[str] = None      # caption written by Gemini or the admin (Post creation): used instead of the default


def hashtag(keyword: str) -> Optional[str]:
    """"málaga vs barcelona" -> "#MalagaVsBarcelona". None when nothing usable is left (e.g. non-Latin script) or it is too long."""
    plain = unicodedata.normalize("NFKD", keyword or "").encode("ascii", "ignore").decode()
    words = [w for w in re.split(r"[^A-Za-z0-9]+", plain) if w]
    tag = "".join(w[:1].upper() + w[1:] for w in words)
    return f"#{tag}" if tag and not tag.isdigit() and len(tag) <= 28 else None


def keyword_line(keyword: Optional[str]) -> Optional[str]:
    """The keyword in plain words when it can't be a hashtag (non-Latin script, too long), so the post still names it."""
    kw = " ".join((keyword or "").split())
    return f"🔎 {clip(kw, 60)}" if kw and not kw.isdigit() else None


def caption(post: Post, limit: int, url_in_text: bool, url_chars: Optional[int] = None) -> str:
    """The publishing queue's post: the trending search as a hashtag, then the headline. The link card under it is the clickable
    article; platforms that attach no card get the link as a last line. Fits `limit`: the headline is shortened first, and the
    hashtag is dropped if the headline would get too short. `url_chars`: what the platform counts for a link (X: always 23)."""
    link = (url_chars or len(post.url)) + 2 if url_in_text else 0
    tag = hashtag(post.keyword or "") or keyword_line(post.keyword)
    if tag and limit - link - len(tag) - 2 < min(40, len(post.headline)):
        tag = None
    room = limit - link - (len(tag) + 2 if tag else 0)
    return "\n\n".join(x for x in (tag, clip(post.headline, room), post.url if url_in_text else None) if x)


@dataclass
class Published:
    post_id: str
    post_url: Optional[str] = None


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class Found:
    external_id: str
    name: str
    kind: str
    grant: Grant
    extra: Dict[str, Any] = field(default_factory=dict)


def _expiry(seconds: Any) -> Optional[datetime]:
    try:
        return utcnow() + timedelta(seconds=int(seconds)) if seconds else None
    except (TypeError, ValueError):
        return None


def _grant(data: dict, previous_refresh: Optional[str] = None) -> Grant:
    if not data.get("access_token"):
        raise Revoked(f"no access token returned ({data.get('error') or 'unknown error'})")
    return Grant(data["access_token"], data.get("refresh_token") or previous_refresh, _expiry(data.get("expires_in")),
                 _expiry(data.get("refresh_token_expires_in")))


def _basic(client_id: str, secret: str) -> Dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()}


async def _call(method: str, url: str, *, token_call: bool = False, want_headers: bool = False, **kw) -> Any:
    """JSON from the platform. 401, Meta error 190 and invalid_grant mean access was withdrawn (Revoked)."""
    headers = {"User-Agent": get_settings().social_user_agent, "Accept": "application/json", **kw.pop("headers", {})}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport) as client:
            res = await client.request(method, url, headers=headers, **kw)
    except httpx.HTTPError as e:
        raise PlatformError(f"could not reach the platform ({type(e).__name__})") from e
    try:
        data = res.json() if res.content else {}
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data, dict) else None
    meta_code = err.get("code") if isinstance(err, dict) else None
    if res.status_code == 401 or meta_code == 190 or (token_call and err in ("invalid_grant", "invalid_token")):
        raise Revoked(_message(data, res.status_code))
    if not res.is_success or (token_call and err):
        raise PlatformError(_message(data, res.status_code))
    return (data, res.headers) if want_headers else data


def _message(data: Any, status: int) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:300]
        return str(data.get("error_description") or data.get("message") or err or f"HTTP {status}")[:300]
    return f"HTTP {status}"


class Provider:
    platform = ""
    name = ""
    kind = ""
    pkce = False

    def credentials(self) -> tuple:
        raise NotImplementedError

    def configured(self) -> bool:
        return all(self.credentials())

    def setup_problem(self) -> Optional[str]:
        """A clear reason the platform would refuse the sign-in with these settings (shown instead of its own error page)."""
        return None

    def authorize_url(self, state: str, challenge: str) -> str:
        raise NotImplementedError

    async def exchange(self, code: str, verifier: str) -> Grant:
        raise NotImplementedError

    async def discover(self, grant: Grant) -> List[Found]:
        raise NotImplementedError

    async def refresh(self, refresh_token: str) -> Grant:
        raise Revoked("this platform does not refresh tokens; reconnect the account")

    async def check(self, token: str, row: dict) -> str:
        raise NotImplementedError

    async def revoke(self, token: str, refresh_token: Optional[str]) -> bool:
        return False   # not offered by the platform: remove the app in the platform's own settings

    limit = 3000           # characters the platform allows in the text below
    link_attached = True   # the link goes as a link card / URL field, not inside the text
    title_only = False     # the text is a post title (Reddit, Pinterest): just the headline, no hook / call to action / hashtags
    url_chars: Optional[int] = None   # characters the platform counts for a link in the text, when it differs from its length

    def attaches_link(self, post: Post) -> bool:
        """True when the platform shows the article as its own clickable card, so the text needs no link."""
        return self.link_attached

    def text(self, post: Post) -> str:
        """Exactly the text that is posted. Used by publish and by the caption preview."""
        if post.custom:
            custom = post.custom
            tag = None if self.title_only else hashtag(post.keyword or "")
            if tag and tag.lower() not in custom.lower():      # Gemini's / the admin's words still carry the keyword, on line one
                first, _, rest = custom.partition("\n")
                custom = f"{first} {tag}" + (f"\n{rest}" if rest else "")
            if self.attaches_link(post):
                return clip(custom, self.limit)
            link = f"\n\n{post.url}"
            return clip(custom, self.limit - ((self.url_chars + 2) if self.url_chars else len(link))) + link
        if self.title_only:
            return clip(post.headline, self.limit)
        return caption(post, self.limit, url_in_text=not self.attaches_link(post), url_chars=self.url_chars)

    def cannot_post(self, post: Post) -> Optional[str]:
        return None

    async def publish(self, token: str, row: dict, post: Post) -> Published:
        raise PlatformError(f"posting to {self.name} is not built yet")


def _redirect() -> str:
    return get_settings().distribution_redirect_url


# ---------------------------------------------------------------- Meta: Facebook Pages + Instagram Business (one app)
class _Meta(Provider):
    scopes = ""
    config_key = ""     # Settings field holding this platform's Facebook Login for Business configuration id

    def config_id(self) -> str:
        return getattr(get_settings(), self.config_key, "") if self.config_key else ""

    def credentials(self):
        s = get_settings()
        return s.meta_app_id, s.meta_app_secret

    def _graph(self, path: str) -> str:
        return f"https://graph.facebook.com/{get_settings().meta_graph_version}/{path}"

    def authorize_url(self, state, challenge):
        s = get_settings()
        # Business apps (Facebook Login for Business) reject a plain scope list ("Invalid Scopes"): they take the permissions from a
        # saved configuration instead, passed as config_id. Classic apps still use scope.
        cfg = self.config_id()
        grant = {"config_id": cfg} if cfg else {"scope": self.scopes}
        return f"https://www.facebook.com/{s.meta_graph_version}/dialog/oauth?" + urlencode(
            {"client_id": s.meta_app_id, "redirect_uri": _redirect(), "state": state, "response_type": "code", **grant})

    async def exchange(self, code, verifier):
        s = get_settings()
        short = await _call("GET", self._graph("oauth/access_token"), token_call=True, params={
            "client_id": s.meta_app_id, "client_secret": s.meta_app_secret, "redirect_uri": _redirect(), "code": code})
        # Page tokens taken from a long-lived user token do not expire.
        long = await _call("GET", self._graph("oauth/access_token"), token_call=True, params={
            "grant_type": "fb_exchange_token", "client_id": s.meta_app_id, "client_secret": s.meta_app_secret,
            "fb_exchange_token": short["access_token"]})
        return _grant(long)

    async def _pages(self, grant: Grant) -> list:
        data = await _call("GET", self._graph("me/accounts"), params={
            "fields": "id,name,access_token,instagram_business_account{id,username}", "limit": 100, "access_token": grant.access_token})
        return data.get("data", [])


class Facebook(_Meta):
    platform, name, kind = "facebook", "Facebook", "Facebook Page"
    limit = 63206
    config_key = "meta_facebook_config_id"
    scopes = "pages_show_list,pages_read_engagement,pages_manage_posts"

    async def discover(self, grant):
        return [Found(p["id"], p["name"], self.kind, Grant(p["access_token"])) for p in await self._pages(grant) if p.get("access_token")]

    async def check(self, token, row):
        return (await _call("GET", self._graph(row["external_id"]), params={"fields": "name", "access_token": token}))["name"]

    # The publishing queue SHARES the article: a link post, so Facebook shows its clickable card (the page's og:image, title and
    # domain). Post creation PUBLISHES an update: its rendered post image as a photo, with the link in the caption; if Facebook
    # refuses the picture it becomes a link post.
    @staticmethod
    def card(post: Post) -> Optional[str]:
        return post.image_url if post.image_url and "/post-image/" in post.image_url else None

    def attaches_link(self, post):
        return self.card(post) is None

    async def publish(self, token, row, post):
        text, card = self.text(post), self.card(post)
        if card:
            try:
                data = await _call("POST", self._graph(f"{row['external_id']}/photos"), data={"url": card, "caption": text, "access_token": token})
            except Revoked:
                raise
            except PlatformError as e:
                if str(e).startswith("could not reach"):     # the request may have landed: never risk a second post
                    raise                                    # anything else: Facebook refused the picture, post the link instead
            else:
                pid = data.get("post_id") or data["id"]
                return Published(pid, f"https://www.facebook.com/{pid}")
            if post.url not in text:
                text = f"{text}\n\n{post.url}"
        if not await self.readable(token, post.url):
            raise NotReadable("Facebook couldn’t read the article page (no title or picture), so it wasn’t posted with an empty preview.")
        data = await _call("POST", self._graph(f"{row['external_id']}/feed"), data={"message": text, "link": post.url, "access_token": token})
        return Published(data["id"], f"https://www.facebook.com/{data['id']}")

    async def readable(self, token: str, url: str) -> bool:
        """Asks Facebook to read the link now (the Sharing Debugger's "Scrape Again"), which also replaces a bad preview it
        cached earlier. False only when Facebook answered without the page's title or picture; if the scrape call itself
        fails, posting goes ahead as before (a Graph hiccup must not stop the queue)."""
        try:
            og = await _call("POST", self._graph(""), data={"id": url, "scrape": "true", "access_token": token})
        except Revoked:
            raise
        except PlatformError:
            return True
        return bool(og.get("image")) and bool(og.get("title")) and og.get("title") != og.get("url")


class Instagram(_Meta):
    platform, name, kind = "instagram", "Instagram", "Instagram Business"
    limit, link_attached = 2200, False
    config_key = "meta_instagram_config_id"

    def config_id(self) -> str:   # one configuration can carry both sets of permissions
        s = get_settings()
        return s.meta_instagram_config_id or s.meta_facebook_config_id

    scopes = "pages_show_list,business_management,instagram_basic,instagram_content_publish"

    async def discover(self, grant):
        out = []
        for p in await self._pages(grant):
            ig = p.get("instagram_business_account")
            if ig and p.get("access_token"):
                out.append(Found(ig["id"], "@" + ig.get("username", ig["id"]), self.kind, Grant(p["access_token"]), {"page_id": p["id"]}))
        return out

    async def check(self, token, row):
        return "@" + (await _call("GET", self._graph(row["external_id"]), params={"fields": "username", "access_token": token}))["username"]

    def cannot_post(self, post):
        return None if post.image_url else "Instagram needs an image and this article has none."

    async def publish(self, token, row, post):
        ig = row["external_id"]
        box = await _call("POST", self._graph(f"{ig}/media"), data={"image_url": post.image_url, "caption": self.text(post), "access_token": token})
        data = await _call("POST", self._graph(f"{ig}/media_publish"), data={"creation_id": box["id"], "access_token": token})
        return Published(data["id"])


# ---------------------------------------------------------------- X (OAuth 2.0 with PKCE, confidential client)
class X(Provider):
    platform, name, kind, pkce = "x", "X", "X account", True
    limit, link_attached = 280, False
    url_chars = 23          # every link counts as 23 characters of the 280

    def credentials(self):
        s = get_settings()
        return s.x_client_id, s.x_client_secret

    def setup_problem(self):
        # X's OAuth 2.0 Client ID is base64 of "<id>:1:ci". The 25-character API Key (OAuth 1.0a consumer key) looks similar but
        # makes x.com answer "You weren't able to give access to the App".
        cid = get_settings().x_client_id
        try:
            ok = base64.urlsafe_b64decode(cid + "=" * (-len(cid) % 4)).decode("ascii").endswith(":ci")
        except (ValueError, UnicodeDecodeError):
            ok = False
        return None if ok else ("X_CLIENT_ID is not an OAuth 2.0 Client ID (it looks like the API Key). In the X developer portal open your app, "
                                "Keys and tokens, OAuth 2.0 Client ID and Client Secret, and use those for X_CLIENT_ID and X_CLIENT_SECRET.")

    def authorize_url(self, state, challenge):
        return "https://x.com/i/oauth2/authorize?" + urlencode({
            "response_type": "code", "client_id": get_settings().x_client_id, "redirect_uri": _redirect(), "state": state,
            "scope": "tweet.read tweet.write users.read offline.access", "code_challenge": challenge, "code_challenge_method": "S256"})

    async def _token(self, form: dict, previous=None) -> Grant:
        return _grant(await _call("POST", "https://api.x.com/2/oauth2/token", token_call=True, data=form,
                                  headers=_basic(*self.credentials())), previous)

    async def exchange(self, code, verifier):
        return await self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect(), "code_verifier": verifier})

    async def refresh(self, refresh_token):
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token}, refresh_token)

    async def _me(self, token) -> dict:
        return (await _call("GET", "https://api.x.com/2/users/me", headers={"Authorization": f"Bearer {token}"}))["data"]

    async def discover(self, grant):
        me = await self._me(grant.access_token)
        return [Found(me["id"], "@" + me["username"], self.kind, grant)]

    async def check(self, token, row):
        return "@" + (await self._me(token))["username"]

    async def publish(self, token, row, post):
        data = (await _call("POST", "https://api.x.com/2/tweets", json={"text": self.text(post)}, headers={"Authorization": f"Bearer {token}"}))["data"]
        return Published(data["id"], f"https://x.com/i/web/status/{data['id']}")

    async def revoke(self, token, refresh_token):
        await _call("POST", "https://api.x.com/2/oauth2/revoke", data={"token": refresh_token or token,
                    "token_type_hint": "refresh_token" if refresh_token else "access_token"}, headers=_basic(*self.credentials()))
        return True


# ---------------------------------------------------------------- LinkedIn Pages (Community Management API)
class LinkedIn(Provider):
    platform, name, kind = "linkedin", "LinkedIn", "LinkedIn Page"

    def credentials(self):
        s = get_settings()
        return s.linkedin_client_id, s.linkedin_client_secret

    def authorize_url(self, state, challenge):
        return "https://www.linkedin.com/oauth/v2/authorization?" + urlencode({
            "response_type": "code", "client_id": get_settings().linkedin_client_id, "redirect_uri": _redirect(), "state": state,
            "scope": "r_organization_admin w_organization_social"})

    async def _token(self, form: dict, previous=None) -> Grant:
        cid, secret = self.credentials()
        return _grant(await _call("POST", "https://www.linkedin.com/oauth/v2/accessToken", token_call=True,
                                  data={**form, "client_id": cid, "client_secret": secret}), previous)

    async def exchange(self, code, verifier):
        return await self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect()})

    async def refresh(self, refresh_token):   # only apps LinkedIn approved for refresh tokens get one
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token}, refresh_token)

    @staticmethod
    def _headers(token):
        return {"Authorization": f"Bearer {token}", "LinkedIn-Version": get_settings().linkedin_api_version, "X-Restli-Protocol-Version": "2.0.0"}

    async def _org_name(self, token, org_id) -> str:
        return (await _call("GET", f"https://api.linkedin.com/rest/organizations/{org_id}", headers=self._headers(token)))["localizedName"]

    async def discover(self, grant):
        acls = await _call("GET", "https://api.linkedin.com/rest/organizationAcls", headers=self._headers(grant.access_token),
                           params={"q": "roleAssignee", "role": "ADMINISTRATOR", "state": "APPROVED"})
        out = []
        for el in acls.get("elements", []):
            org_id = str(el.get("organization", "")).rsplit(":", 1)[-1]
            if org_id:
                out.append(Found(org_id, await self._org_name(grant.access_token, org_id), self.kind, grant))
        return out

    async def check(self, token, row):
        return await self._org_name(token, row["external_id"])

    async def publish(self, token, row, post):
        _, headers = await _call("POST", "https://api.linkedin.com/rest/posts", want_headers=True, headers=self._headers(token), json={
            "author": f"urn:li:organization:{row['external_id']}", "commentary": self.text(post), "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
            "content": {"article": {"source": post.url, "title": clip(post.headline, 400)}},
            "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False})
        urn = headers.get("x-restli-id") or ""
        return Published(urn, f"https://www.linkedin.com/feed/update/{urn}" if urn else None)

    async def revoke(self, token, refresh_token):
        cid, secret = self.credentials()
        await _call("POST", "https://www.linkedin.com/oauth/v2/revoke", data={"token": token, "client_id": cid, "client_secret": secret})
        return True


# ---------------------------------------------------------------- Pinterest
class Pinterest(Provider):
    platform, name, kind = "pinterest", "Pinterest", "Pinterest Business"
    limit, title_only = 100, True

    def credentials(self):
        s = get_settings()
        return s.pinterest_client_id, s.pinterest_client_secret

    def authorize_url(self, state, challenge):
        return "https://www.pinterest.com/oauth/?" + urlencode({
            "response_type": "code", "client_id": get_settings().pinterest_client_id, "redirect_uri": _redirect(), "state": state,
            "scope": "boards:read,pins:read,pins:write,user_accounts:read"})

    async def _token(self, form: dict, previous=None) -> Grant:
        return _grant(await _call("POST", "https://api.pinterest.com/v5/oauth/token", token_call=True, data=form,
                                  headers=_basic(*self.credentials())), previous)

    async def exchange(self, code, verifier):
        return await self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect()})

    async def refresh(self, refresh_token):
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token}, refresh_token)

    async def _me(self, token) -> dict:
        return await _call("GET", "https://api.pinterest.com/v5/user_account", headers={"Authorization": f"Bearer {token}"})

    async def discover(self, grant):
        me = await self._me(grant.access_token)
        kind = self.kind if me.get("account_type") == "BUSINESS" else "Pinterest account"
        return [Found(str(me.get("id") or me["username"]), me["username"], kind, grant)]

    async def check(self, token, row):
        return (await self._me(token))["username"]

    def cannot_post(self, post):
        return "Pinterest posting needs a board choice, which is not built yet."


# ---------------------------------------------------------------- Reddit
class Reddit(Provider):
    platform, name, kind = "reddit", "Reddit", "Reddit account"
    limit, title_only = 300, True   # the post title; the link is the post itself

    def credentials(self):
        s = get_settings()
        return s.reddit_client_id, s.reddit_client_secret

    def authorize_url(self, state, challenge):
        return "https://www.reddit.com/api/v1/authorize?" + urlencode({
            "client_id": get_settings().reddit_client_id, "response_type": "code", "state": state, "redirect_uri": _redirect(),
            "duration": "permanent", "scope": "identity submit read"})

    async def _token(self, form: dict, previous=None) -> Grant:
        return _grant(await _call("POST", "https://www.reddit.com/api/v1/access_token", token_call=True, data=form,
                                  headers=_basic(*self.credentials())), previous)

    async def exchange(self, code, verifier):
        return await self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect()})

    async def refresh(self, refresh_token):
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token}, refresh_token)

    async def _me(self, token) -> dict:
        return await _call("GET", "https://oauth.reddit.com/api/v1/me", headers={"Authorization": f"Bearer {token}"})

    async def discover(self, grant):
        me = await self._me(grant.access_token)
        return [Found(me["id"], "u/" + me["name"], self.kind, grant)]

    async def check(self, token, row):
        return "u/" + (await self._me(token))["name"]

    async def publish(self, token, row, post):   # posts to the account's own profile (u_<name>) unless extra.subreddit is set
        sr =(row.get("extra") or {}).get("subreddit") or "u_" + row["name"][2:]
        data = await _call("POST", "https://oauth.reddit.com/api/submit", headers={"Authorization": f"Bearer {token}"},
                           data={"sr": sr, "kind": "link", "title": self.text(post), "url": post.url, "api_type": "json", "resubmit": "true"})
        body = (data.get("json") or {})
        if body.get("errors"):
            raise PlatformError(str(body["errors"])[:300])
        d = body.get("data") or {}
        return Published(d.get("name") or d.get("id") or "", d.get("url"))

    async def revoke(self, token, refresh_token):
        await _call("POST", "https://www.reddit.com/api/v1/revoke_token", headers=_basic(*self.credentials()),
                    data={"token": refresh_token or token, "token_type_hint": "refresh_token" if refresh_token else "access_token"})
        return True


PROVIDERS: Dict[str, Provider] = {p.platform: p for p in (Facebook(), Instagram(), X(), LinkedIn(), Pinterest(), Reddit())}


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
