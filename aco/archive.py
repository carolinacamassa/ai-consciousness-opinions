"""Client for the Community Archive API v1 (https://analytics.community-archive.org/v1).

Needs a personal key, created at https://www.community-archive.org/settings/api-keys and passed
as CA_API_KEY. Limits: 60 requests a minute and 20,000 a day per key, two at a time."""

import time
from collections.abc import Iterator
from datetime import datetime, timezone

import httpx

from . import config

SEARCH_PAGE = 50       # the most /tweets/search returns per request
SEARCH_MAX_OFFSET = 5000  # search pages stop here; a query with more results must be narrowed
PAGE = 200             # the most /tweets and /accounts/{id}/tweets return per request
IDS = 100              # the most ids /tweets and /accounts look up at once
MIN_INTERVAL = 1.05    # seconds between requests, to stay under 60 a minute

_client = None
_last = 0.0


class TooBroad(RuntimeError):
    """A search with more results than the API will page through (or over its query budget):
    the caller narrows the date range."""


def _get(path: str, params: dict) -> dict:
    global _client, _last
    if _client is None:
        if not config.CA_API_KEY:
            raise RuntimeError("Set CA_API_KEY to a Community Archive API key "
                               "(https://www.community-archive.org/settings/api-keys).")
        _client = httpx.Client(base_url=config.CA_API_URL, timeout=90,
                               headers={"Authorization": f"Bearer {config.CA_API_KEY}"})
    error = None
    for attempt in range(6):
        time.sleep(max(0.0, _last + MIN_INTERVAL - time.monotonic()))
        _last = time.monotonic()
        try:
            r = _client.get(path.lstrip("/"), params=params)
        except httpx.TransportError as e:
            error = repr(e)
            time.sleep(2 ** attempt)
            continue
        if r.status_code in (429, 503):
            error = f"HTTP {r.status_code}"
            time.sleep(int(r.headers.get("Retry-After") or 5))
            continue
        if r.status_code == 422:
            raise TooBroad(f"{path}: {r.text[:300]}")
        if r.status_code >= 500:
            error = f"HTTP {r.status_code}: {r.text[:300]}"
            time.sleep(2 ** attempt)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{path} {params}: HTTP {r.status_code}: {r.text[:300]}")
        return r.json()
    raise RuntimeError(f"giving up on {path}: {error}")


def iso(ts: str | None) -> str | None:
    """The API's '2026-12-03T00:51:44.000Z' as stored here: '2026-12-03T00:51:44+00:00'."""
    if not ts:
        return ts
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00")


def _raw(t: dict) -> dict:
    """An API tweet with its timestamp in the stored format; other fields as the API names them."""
    return dict(t, created_at=iso(t.get("created_at")))


def normalize(t: dict) -> dict:
    """An API tweet as a row of the tweets table (see db.upsert_tweet)."""
    return dict(
        tweet_id=t["tweet_id"], account_id=t.get("account_id"), username=t.get("username"),
        display_name=t.get("account_display_name"), avatar=t.get("avatar_media_url"),
        created_at=iso(t.get("created_at")), full_text=t.get("full_text"),
        likes=t.get("favorite_count") or 0, retweets=t.get("retweet_count") or 0,
        reply_to_tweet_id=t.get("reply_to_tweet_id"), reply_to_user_id=t.get("reply_to_user_id"),
        reply_to_username=t.get("reply_to_username"), quoted_tweet_id=t.get("quoted_tweet_id"),
        conversation_id=t.get("conversation_id"),
        media=[dict(url=m["media_url"], type=m.get("media_type"), w=m.get("width"), h=m.get("height"))
               for m in t.get("media") or [] if m.get("media_url")],
        urls=[dict(url=u["url"], expanded=u.get("expanded_url"), display=u.get("display_url"))
              for u in t.get("urls") or [] if u.get("url")],
    )


def search(q: str, since: str, until: str) -> Iterator[list[dict]]:
    """Pages of tweets matching `q` created on days since..until (YYYY-MM-DD, both included), newest
    first, retweets left out. A query with spaces is searched as a phrase. English stemming:
    "conscious" also matches "consciousness". Raises TooBroad past the API's 5,000-result limit."""
    offset = 0
    while True:
        d = _get("tweets/search", dict(q=q, mode="phrase" if " " in q else "all", since=since, until=until,
                                       exclude_retweets="true", sort="newest", limit=SEARCH_PAGE, offset=offset))
        if d["data"]:
            yield [_raw(t) for t in d["data"]]
        offset = d.get("next_offset")
        if offset is None:
            return
        if offset >= SEARCH_MAX_OFFSET:
            raise TooBroad(f"'{q}' {since}..{until}: more than {SEARCH_MAX_OFFSET} results")


def window(since: str, until: str) -> Iterator[list[dict]]:
    """Pages of every tweet the archive holds created in [since, until) (ISO timestamps, at most
    31 days apart)."""
    cursor = None
    while True:
        d = _get("tweets", dict(since=since, until=until, limit=PAGE, **({"cursor": cursor} if cursor else {})))
        if d["data"]:
            yield [_raw(t) for t in d["data"]]
        cursor = d.get("next_cursor")
        if not cursor:
            return


def _chunks(ids, n=IDS):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def fetch_tweets(ids) -> dict[str, dict]:
    """Full tweets (author, counts, media, urls) keyed by id; missing or withdrawn ids are absent."""
    out = {}
    for chunk in _chunks(set(ids)):
        for t in _get("tweets", dict(ids=",".join(chunk)))["data"]:
            out[t["tweet_id"]] = normalize(t)
    return out


def authors(ids) -> dict[str, str]:
    """account_id of each tweet id; tweets missing from the archive are absent."""
    return {tid: t["account_id"] for tid, t in fetch_tweets(ids).items() if t["account_id"]}


def conversations(ids) -> dict[str, str]:
    """conversation_id (the id of the conversation's first tweet) of each tweet id."""
    return {tid: t["conversation_id"] for tid, t in fetch_tweets(ids).items() if t["conversation_id"]}


def accounts(ids) -> dict[str, dict]:
    """Profiles (username, account_display_name, avatar_media_url, ...) keyed by account id."""
    out = {}
    for chunk in _chunks(set(ids)):
        for a in _get("accounts", dict(ids=",".join(chunk)))["data"]:
            out[a["account_id"]] = a
    return out


def fetch_threads(roots: dict[str, dict], days: int = 3) -> dict[str, list[dict]]:
    """For each root tweet (id -> its normalized tweet), the author's own continuation of it:
    their tweets in that conversation, within `days` of the root, that reply to the root or to
    an earlier continuation, oldest first. Their replies to other people are left out."""
    out: dict[str, list[dict]] = {}
    for root, t in roots.items():
        start = datetime.fromisoformat(t["created_at"])
        end = start.timestamp() + days * 86400
        until = datetime.fromtimestamp(min(end, time.time()), timezone.utc)
        kept, thread, cursor = {root}, [], None
        while True:
            d = _get(f"accounts/{t['account_id']}/tweets",
                     dict(order="asc", since=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                          until=until.strftime("%Y-%m-%dT%H:%M:%SZ"), limit=PAGE,
                          **({"cursor": cursor} if cursor else {})))
            for x in d["data"]:
                if (x.get("conversation_id") == root and x["tweet_id"] != root
                        and x.get("reply_to_tweet_id") in kept):
                    kept.add(x["tweet_id"])
                    thread.append(normalize(x))
            cursor = d.get("next_cursor")
            if not cursor:
                break
        out[root] = thread
    return out
