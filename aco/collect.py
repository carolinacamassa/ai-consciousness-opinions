"""Find original tweets and quote tweets matching the searches, and hydrate them with their
quoted tweet, the author's own thread under them, top replies and media.

Replies to other people are not opinions here and never enter the pipeline. A tweet that
continues its author's own thread stands for that thread: the thread's first tweet becomes
the candidate, and the whole thread is graded as one opinion."""

import json
from datetime import date, datetime, timedelta, timezone

from . import archive, config, db, runlog

LOOKBACK_DAYS = 4        # each run searches tweets created in the last this-many days (the archive gets them late)
DEEP_EVERY_DAYS = 7      # ...and this often every day since START_DATE, for archives uploaded late
SWEEP_FIRST_DAYS = 14    # the first sweep for replies and quotes reaches back this far
# The archive gets most tweets a day or more after they were posted, and nearly all within three
# days, so the sweep reads each hour twice: a day later, so replies and quotes show up soon, and
# three days later, for the ones that came late. Each pass keeps its own place in the state table.
SWEEP_PASSES = (("sweep_cursor", timedelta(days=3)), ("sweep_fresh_cursor", timedelta(days=1)))
SWEEP_STEP = timedelta(hours=12)    # each pass saves its place after each step...
SWEEP_MAX = timedelta(days=3)       # ...and reads at most this much per run (~50k tweets a day, 200 a request)
GRADE_COLS = ("is_report", "kind", "stance", "score", "claim", "classified_at", "arguments", "arguments_version",
              "tagged_at")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_reply(t: dict) -> bool:
    """Replies carry reply_to_tweet_id, but the archive sometimes drops it; a tweet that sits in
    someone else's conversation (conversation_id not its own id) is a reply too."""
    return bool(t.get("reply_to_tweet_id")) or bool(t.get("conversation_id") and t["conversation_id"] != t["tweet_id"])


def thread_roots(tweets: dict[str, dict]) -> dict[str, str | None]:
    """For replies (tweet id -> tweet with account_id, reply_to_tweet_id, reply_to_user_id and
    conversation_id), the first tweet of the author's own thread they continue, or None for a reply
    to someone else. When the archive lost the replied-to id, the conversation's first tweet being
    the author's own decides."""
    unknown = {t["reply_to_tweet_id"] for t in tweets.values()
               if t.get("reply_to_tweet_id") and not t.get("reply_to_user_id")}
    parents = archive.authors(unknown) if unknown else {}
    own = {tid: t for tid, t in tweets.items() if t.get("account_id") and (
        (t.get("reply_to_user_id") or parents.get(t["reply_to_tweet_id"])) == t["account_id"]
        if t.get("reply_to_tweet_id") else True)}
    missing = [tid for tid, t in own.items() if not t.get("conversation_id")]
    conv = {tid: t.get("conversation_id") for tid, t in own.items()}
    conv.update(archive.conversations(missing) if missing else {})
    starters = archive.authors({c for c in conv.values() if c and c not in tweets})
    starters.update({c: tweets[c]["account_id"] for c in conv.values() if c in tweets})
    out = {tid: None for tid in tweets}
    for tid, t in own.items():
        root = conv.get(tid)
        if root and root != tid and starters.get(root) == t["account_id"]:
            out[tid] = root
    return out


def _add_candidate(con, tid: str, labels: list[str]) -> bool:
    old = con.execute("SELECT searches FROM reports WHERE tweet_id=?", (tid,)).fetchone()
    if old:
        merged = sorted(set(json.loads(old["searches"] or "[]")) | set(labels))
        con.execute("UPDATE reports SET searches=? WHERE tweet_id=?", (json.dumps(merged), tid))
        return False
    con.execute("INSERT INTO reports(tweet_id, searches) VALUES (?,?)", (tid, json.dumps(sorted(set(labels)))))
    return True


def ingest(con, rows: list[dict], label: str) -> int:
    """Register new candidates from a page of search results and refresh counts of
    tweets we already hold. Returns the number of new candidates."""
    # Engagement counts move after capture; keep ours current.
    con.executemany(
        "UPDATE tweets SET likes=MAX(likes,?), retweets=MAX(retweets,?) WHERE tweet_id=?",
        [(r["favorite_count"] or 0, r["retweet_count"] or 0, r["tweet_id"]) for r in rows])

    originals, replies = [], {}
    for r in rows:
        if r["created_at"] < config.START_DATE or (r["full_text"] or "").startswith("RT @"):
            continue
        if r.get("reply_to_tweet_id"):
            replies[r["tweet_id"]] = r
        else:
            originals.append(r["tweet_id"])

    roots = thread_roots(replies) if replies else {}
    threads = sorted({root for root in roots.values() if root})
    runlog.add("scanned", len(rows))
    runlog.add("replies skipped", sum(1 for root in roots.values() if not root))
    new = sum(_add_candidate(con, tid, [label]) for tid in originals)
    for root in threads:
        if not _add_candidate(con, root, [label]):
            # A continuation we don't hold yet: the thread grew, fetch it again.
            held = con.execute("SELECT thread_ids FROM reports WHERE tweet_id=?", (root,)).fetchone()
            held = set(json.loads(held["thread_ids"] or "[]")) if held else set()
            if any(r == root and tid not in held for tid, r in roots.items()):
                con.execute("UPDATE reports SET hydrated=0 WHERE tweet_id=? AND hydrated=1", (root,))
        else:
            new += 1
    con.commit()
    runlog.add("candidates", new)
    return new


def _search(q: str, since: date, until: date) -> list[list[dict]]:
    """Pages of one search over the days since..until. The API pages through at most 5,000
    results, so a query with more is split by date; past that on a single day, the first 5,000
    are kept and the rest skipped with a warning."""
    pages = []
    try:
        for page in archive.search(q, since.isoformat(), until.isoformat()):
            pages.append(page)
        return pages
    except archive.TooBroad:
        if since >= until:
            print(f"::warning::'{q}' on {since}: more results than the archive's search pages through; "
                  f"kept the first {sum(map(len, pages))}.", flush=True)
            runlog.add("searches cut short")
            return pages
        runlog.add("searches split")
        mid = since + (until - since) // 2
        return _search(q, since, mid) + _search(q, mid + timedelta(days=1), until)


def _search_days(con, since: date, until: date, totals: dict) -> int:
    """Run every search over tweets created on days since..until; add each search's matches and
    new candidates to totals."""
    new = 0
    for label, queries in config.SEARCHES.items():
        for q in queries:
            pages = _search(q, since, until)
            found = sum(ingest(con, page, label) for page in pages)
            matches, before = totals.get(label, (0, 0))
            totals[label] = (matches + sum(map(len, pages)), before + found)
            new += found
    return new


def _report(verb: str, totals: dict):
    for label, (matches, found) in totals.items():
        print(f"  {verb} '{label}': {matches} matches, {found} new candidates", flush=True)


def backfill(con, since: str | None = None):
    """Run every search over tweets created since `since` (default config.START_DATE), a month at
    a time, newest first. Runs weekly too: the archive gets old tweets whenever someone uploads
    their archive, and search by creation date only finds them by looking again."""
    since = since or config.START_DATE
    first, today, totals, new = date.fromisoformat(since[:10]), _now().date(), {}, 0
    end = today
    while end >= first:
        start = max(first, end - timedelta(days=30))
        new += _search_days(con, start, end, totals)
        end = start - timedelta(days=1)
    _report("backfill", totals)
    done = db.get_state(con, "searched_since")
    db.set_state(con, "searched_since", min(done, since) if done else since)
    db.set_state(con, "deep_searched_at", _iso(_now()))
    print(f"backfill done: {new} new candidates since {since}")


def needs_backfill(con) -> bool:
    """True when config.START_DATE is earlier than anything searched so far, or the weekly search
    over every day since it is due."""
    done, deep = db.get_state(con, "searched_since"), db.get_state(con, "deep_searched_at")
    return (not done or config.START_DATE < done or not deep
            or datetime.fromisoformat(deep) < _now() - timedelta(days=DEEP_EVERY_DAYS))


def incremental(con):
    """Run every search over tweets created in the last LOOKBACK_DAYS days. Search goes by day of
    creation, so each run looks at a few days again: tweets reach the archive with a delay."""
    today = _now().date()
    totals = {}
    new = _search_days(con, today - timedelta(days=LOOKBACK_DAYS), today, totals)
    _report("incremental", totals)
    print(f"incremental: {new} new candidates in the last {LOOKBACK_DAYS} days")


def exclude_accounts(con) -> int:
    """Set aside candidates from config.EXCLUDED_ACCOUNTS (their grades, if any, stay)."""
    if not config.EXCLUDED_ACCOUNTS:
        return 0
    n = con.execute(
        f"UPDATE reports SET unit='excluded' WHERE unit IN {db.UNITS} AND tweet_id IN "
        f"(SELECT tweet_id FROM tweets WHERE lower(username) IN ({','.join('?' * len(config.EXCLUDED_ACCOUNTS))}))",
        config.EXCLUDED_ACCOUNTS).rowcount
    con.commit()
    if n:
        print(f"  excluded {n} candidates from {', '.join(config.EXCLUDED_ACCOUNTS)}")
    return n


def hydrate(con, limit: int | None = None, batch: int = 100):
    """Fetch pending candidates, newest first, with their quoted tweet and the author's thread
    under them (about one API request each; at most `limit` per call, so a large backlog drains
    over several runs). Candidates that turn out to be replies are dropped, or replaced by the
    first tweet of the author's thread they continue. Replies to them come from sweep()."""
    done = 0
    while True:
        n = batch if limit is None else min(batch, limit - done)
        rows = {r["tweet_id"]: r for r in con.execute(
            "SELECT tweet_id, searches, thread_ids FROM reports WHERE hydrated=0 "
            "ORDER BY CAST(tweet_id AS INTEGER) DESC LIMIT ?", (n,))} if n > 0 else {}
        if not rows:
            exclude_accounts(con)
            return
        done += len(rows)
        main = archive.fetch_tweets(rows)

        # Vanished from the archive: nothing to grade.
        for tid in set(rows) - set(main):
            con.execute("UPDATE reports SET hydrated=1, unit='missing', is_report=0 WHERE tweet_id=?", (tid,))

        replies = {tid: t for tid, t in main.items() if is_reply(t)}
        for tid, root in (thread_roots(replies) if replies else {}).items():
            con.execute("DELETE FROM reports WHERE tweet_id=?", (tid,))
            if root and not _add_candidate(con, root, json.loads(rows[tid]["searches"] or "[]")):
                con.execute("UPDATE reports SET hydrated=0 WHERE tweet_id=?", (root,))
        runlog.add("replies dropped", len(replies))

        # A thread started before START_DATE isn't an opinion from the collected period.
        early = {tid for tid, t in main.items() if not is_reply(t) and t["created_at"] < config.START_DATE}
        for tid in early:
            con.execute("UPDATE reports SET hydrated=1, unit='early', is_report=0, created_at=? WHERE tweet_id=?",
                        (main[tid]["created_at"], tid))
        tops = {tid: t for tid, t in main.items() if not is_reply(t) and tid not in early}
        if tops:
            quoted = {t["quoted_tweet_id"] for t in tops.values() if t["quoted_tweet_id"]}
            extra = archive.fetch_tweets(quoted - set(main)) if quoted else {}
            threads = archive.fetch_threads({tid: t for tid, t in tops.items() if t["account_id"]})
            for t in [*tops.values(), *extra.values(), *(x for ts in threads.values() for x in ts)]:
                db.upsert_tweet(con, t)
            for tid, t in tops.items():
                # Keep continuations found before: the lookup only covers a few days after the root.
                held = json.loads(rows[tid]["thread_ids"] or "[]")
                thread_ids = held + [x["tweet_id"] for x in threads.get(tid, []) if x["tweet_id"] not in held]
                if thread_ids != held:
                    # New or longer thread: the opinion has to be graded and tagged again.
                    con.execute(f"UPDATE reports SET {', '.join(f'{c}=NULL' for c in GRADE_COLS)} WHERE tweet_id=?",
                                (tid,))
                con.execute("UPDATE reports SET hydrated=1, unit=?, thread_ids=?, created_at=? WHERE tweet_id=?",
                            ("quote" if t["quoted_tweet_id"] else "original", json.dumps(thread_ids),
                             t["created_at"], tid))
        con.commit()
        runlog.add("hydrated", len(tops))
        print(f"  hydrated {len(tops)} candidates, dropped {len(replies)} replies", flush=True)


def sweep(con):
    """Replies to and quote tweets of the opinions, from every tweet the archive holds that was
    created since the last sweep: the API can't look either up by tweet. Each opinion shows its
    MAX_REPLIES most-liked replies; its quote count is the number of other accounts that quoted
    it, which weighs most in the ranking. See SWEEP_PASSES; a backlog is worked off over several
    runs instead of running past the job's time limit."""
    now = _now().replace(microsecond=0)  # every window edge in whole seconds, as the API takes them
    authors = {r["tweet_id"]: r["account_id"] for r in con.execute(
        "SELECT r.tweet_id, t.account_id FROM reports r JOIN tweets t USING(tweet_id) "
        f"WHERE r.unit IN {db.UNITS} AND r.hydrated=1")}
    full_lag = SWEEP_PASSES[0][1]
    for key, lag in SWEEP_PASSES:
        cursor = db.get_state(con, key)
        cursor = datetime.fromisoformat(cursor) if cursor else now - timedelta(days=SWEEP_FIRST_DAYS)
        if lag < full_lag:  # hours older than this are the full pass's to read
            cursor = max(cursor, now - full_lag)
        _sweep_pass(con, key, authors, cursor, min(cursor + SWEEP_MAX, now - lag), now)


def _sweep_pass(con, key, authors, start, stop, now):
    seen = n_replies = n_quoters = 0
    replied, quoted_all = set(), set()
    first = start
    while start < stop:
        end = min(start + SWEEP_STEP, stop)
        replies: dict[str, dict[str, dict]] = {}
        quoters = set()
        for page in archive.window(_iso(start), _iso(end)):
            seen += len(page)
            for t in page:
                parent, quoted, who = t.get("reply_to_tweet_id"), t.get("quoted_tweet_id"), t.get("account_id")
                # The author's own replies are their thread, not replies to it.
                if parent in authors and who != authors[parent]:
                    replies.setdefault(parent, {})[t["tweet_id"]] = archive.normalize(t)
                if quoted in authors and who and who != authors[quoted]:
                    quoters.add((quoted, who))
        _save_sweep(con, key, replies, quoters, end, now)
        n_replies += sum(map(len, replies.values()))
        n_quoters += len(quoters)
        replied |= set(replies)
        quoted_all |= {q for q, _ in quoters}
        start = end
    runlog.add("swept", seen)
    runlog.add("replies found", n_replies)
    runlog.add("quotes found", n_quoters)
    if seen:
        print(f"sweep ({key}): read {seen} tweets created {_iso(first)} to {_iso(stop)}; "
              f"{n_replies} replies to {len(replied)} opinions, "
              f"{n_quoters} quoting accounts on {len(quoted_all)} opinions", flush=True)


def _save_sweep(con, key, replies, quoters, cursor, now):
    for tid, new in replies.items():
        row = con.execute("SELECT reply_ids FROM reports WHERE tweet_id=?", (tid,)).fetchone()
        old = json.loads(row["reply_ids"] or "[]")
        likes = {r["tweet_id"]: r["likes"] or 0 for r in con.execute(
            f"SELECT tweet_id, likes FROM tweets WHERE tweet_id IN ({','.join('?' * len(old))})", old)} if old else {}
        likes.update({x: t["likes"] for x, t in new.items()})
        keep = sorted(likes, key=lambda x: -likes[x])[:config.MAX_REPLIES]
        for x in keep:
            if x in new:
                db.upsert_tweet(con, new[x])
        con.execute("UPDATE reports SET reply_ids=? WHERE tweet_id=?", (json.dumps(keep), tid))
    con.executemany("INSERT OR IGNORE INTO quoters(tweet_id, account_id) VALUES (?,?)", sorted(quoters))
    con.executemany("UPDATE reports SET quotes=MAX(COALESCE(quotes,0), "
                    "(SELECT COUNT(*) FROM quoters q WHERE q.tweet_id=reports.tweet_id)), quotes_at=? WHERE tweet_id=?",
                    [(_iso(now), q) for q in sorted({q for q, _ in quoters})])
    db.set_state(con, key, _iso(cursor))
    con.commit()
