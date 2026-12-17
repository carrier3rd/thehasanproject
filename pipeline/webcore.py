"""FastAPI app factory shared by the public app (public.db) and the admin app (archive.db)."""
from __future__ import annotations

import base64
import bisect
from html import escape as html_escape
import hmac
import json
import re
import os
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from common import ROOT, Anchors, P, cfg_file
from search import Index, fts_execute, fts_match, hybrid, window_results
import chatflags
import egregious
import features
import feedback
import voicetest

# /api/status sections that Claude writes (claude -p): shown as "pending" while Claude is unavailable
CLAUDE_SECTIONS = {"latest", "weekly", "factchecks", "lowfill", "chat", "spotlight", "chatvs", "receipts", "quiz"}

PAGE = 50
RATE_LIMITED = ("/api/search", "/api/semantic", "/api/chat/search", "/api/chat/author.csv")


def _date(s: str | None) -> str | None:
    s = (s or "").replace("-", "").strip()
    return s if len(s) == 8 and s.isdigit() else None


def create_app(cfg: dict, mode: str = "public") -> FastAPI:
    assert mode in ("public", "admin")
    admin = mode == "admin"
    db_path = P(cfg, "archive_db" if admin else "public_db")
    app = FastAPI(title=f"vod-archive ({mode})", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.index = Index(P(cfg, "index"))
    app.state.embedder = None
    hits: dict[str, deque] = defaultdict(deque)
    static_dirs = ([ROOT / "admin" / "static"] if admin else []) + [ROOT / "web" / "static"]
    thr, margin = cfg["speaker_match_threshold"], cfg["low_confidence_margin"]

    def db() -> sqlite3.Connection:
        # a fresh read-only connection per request: always sees the current file after a public.db swap
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        except sqlite3.OperationalError:
            raise HTTPException(503, "database not available yet")
        con.row_factory = sqlite3.Row
        return con

    def rows(cur) -> list[dict]:
        return [dict(r) for r in cur]

    need_password = not admin and cfg.get("site_password_required", True)
    site_user, site_password = os.environ.get("SITE_USER", "viewer"), os.environ.get("SITE_PASSWORD", "")

    def authorized(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("basic "):
            return False
        try:
            user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user.encode(), site_user.encode()) & hmac.compare_digest(pw.encode(), site_password.encode())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if need_password:
            if not site_password:   # fail closed: never serve the site open by accident
                return JSONResponse({"detail": "site password not configured (SITE_PASSWORD in site.env)"}, status_code=503)
            if not authorized(request):
                return JSONResponse({"detail": "password required"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="VOD archive"'})
        if not admin and path.startswith(RATE_LIMITED):
            ip = request.client.host if request.client else "?"
            fwd = request.headers.get("x-forwarded-for")
            if fwd and ip in ("127.0.0.1", "::1"):
                ip = fwd.split(",")[-1].strip()   # set by our own reverse proxy
            now, q = time.monotonic(), hits[ip]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= cfg["rate_limit_per_minute"]:
                return JSONResponse({"detail": "rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"})
            q.append(now)
            if len(hits) > 50000:
                hits.clear()
        resp = await call_next(request)
        if cfg.get("robots_noindex", True) or admin:
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    @app.get("/api/config")
    def config(request: Request):
        # Twitch's embed `parent` must be the host this page was opened on (ts.net address, 127.0.0.1, ...)
        domain = request.url.hostname or cfg.get("site_domain") or "localhost"
        return {"mode": mode, "site_domain": domain, "chat_window_seconds": cfg["chat_window_seconds"],
                "contact_email": cfg.get("contact_email", ""), "semantic": len(app.state.index) > 0}

    turn_cols = ("t.speaker_score, t.speaker_raw, "
                 f"(t.speaker_score IS NOT NULL AND abs(t.speaker_score - {float(thr)}) < {float(margin)}) AS low_confidence"
                 if admin else "t.low_confidence")
    video_filter = " AND v.transcript_hash IS NOT NULL" if admin else ""

    def date_filters(from_: str, to: str, video: str) -> tuple[str, list]:
        where, params = "", []
        if _date(from_):
            where += " AND v.upload_date >= ?"
            params.append(_date(from_))
        if _date(to):
            where += " AND v.upload_date <= ?"
            params.append(_date(to))
        if video:
            where += " AND v.id = ?"
            params.append(video)
        return where, params

    def turn_filters(speaker: str, from_: str, to: str, include_media: int, video: str) -> tuple[str, list]:
        where, params = date_filters(from_, to, video)
        if speaker:
            where += " AND t.speaker = ?"
            params.append(speaker)
        if not include_media:
            where += " AND t.is_media = 0"
        return where, params

    def chat_filters(author: str, user_id: str, from_: str, to: str, first_msg: int, video: str) -> tuple[str, list]:
        where, params = date_filters(from_, to, video)
        if author.strip():
            where += " AND c.author = ? COLLATE NOCASE"
            params.append(author.strip().lstrip("@"))
        if user_id.strip():
            where += " AND c.user_id = ?"
            params.append(user_id.strip())
        if first_msg:
            where += " AND c.first_msg = 1"
        return where, params

    SORTS = {"newest": "v.upload_date DESC, v.id DESC, {t}", "oldest": "v.upload_date, v.id, {t}"}

    # A chat search matching this many messages or more is "common" (kekw: a million of 26 million, 2026-11-29).
    # Ranking or joining every match took 4 to 30 s; such searches are answered stream by stream instead (below).
    common_at = int(cfg.get("chat_search_common_matches", 50000))

    def chat_ranges(con) -> dict[str, tuple[int, int]] | None:
        """video -> (lowest, highest) public chat id, from public.db's chat_ranges (publish.py), or None when there is
        no such table (archive.db, an older public.db) or two streams' ranges overlap. With disjoint ranges, the chat
        ids between a stream's two bounds are exactly that stream's messages, so the search index alone (no lookup
        of each message) says how many of them match."""
        try:
            got = con.execute("SELECT video_id, lo, hi FROM chat_ranges").fetchall()
        except sqlite3.OperationalError:
            return None
        spans = sorted((lo, hi) for _, lo, hi in got)
        if any(a[1] >= b[0] for a, b in zip(spans, spans[1:])):
            return None
        return {vid: (lo, hi) for vid, lo, hi in got}

    def chat_bounds(ranges, vids) -> tuple[int, int] | None:
        """One id span holding every chat message of `vids` (possibly others too); (1, 0) when none has chat."""
        spans = [ranges[v] for v in vids if v in ranges]
        return (min(s[0] for s in spans), max(s[1] for s in spans)) if spans else (1, 0)

    def fts_count(con, expr: str, lo: int, hi: int, cap: int | None = None) -> int:
        sql = "SELECT rowid FROM chat_fts WHERE chat_fts MATCH ? AND rowid BETWEEN ? AND ?"
        if cap:
            sql += f" LIMIT {int(cap)}"
        return con.execute(f"SELECT COUNT(*) FROM ({sql})", (expr, lo, hi)).fetchone()[0]

    def counts_by_stream(con, plan: dict, vids) -> list[tuple[str, int]]:
        """Matches per stream for `vids`, from the search index alone. One count per stream's id range is quickest for
        words and phrases; a prefix (omegalul*) would be expanded again for every stream (7 s, 2026-11-29), so it is
        read once and each match placed in its stream by id (0.6 s)."""
        expr, ranges = plan["expr"], plan["ranges"]
        if "*" not in expr:
            return [(v, fts_count(con, expr, *ranges[v])) for v in vids if v in ranges]
        spans = sorted((lo, hi, v) for v, (lo, hi) in ranges.items())
        los, n = [s[0] for s in spans], defaultdict(int)
        for (r,) in con.execute("SELECT rowid FROM chat_fts WHERE chat_fts MATCH ? AND rowid BETWEEN ? AND ?",
                                (expr, *plan["bounds"])):
            i = bisect.bisect_right(los, r) - 1
            if i >= 0 and r <= spans[i][1]:
                n[spans[i][2]] += 1
        return [(v, n[v]) for v in vids if v in ranges]

    def is_common(con, expr: str | None, bounds) -> bool:
        if expr is None:
            return False
        lo, hi = bounds or (-(1 << 62), 1 << 62)
        return fts_count(con, expr, lo, hi, common_at) >= common_at

    def common_plan(con, q: str, author: str, vids) -> dict:
        """How to answer a chat text search over the streams `vids`: its MATCH expression, the id ranges, one span
        around those streams' chat, whether the text is common there, and for a common text with an author, the
        same search narrowed to that author inside the search index."""
        expr, ranges = fts_match(con, "chat_fts", q), chat_ranges(con)
        bounds = chat_bounds(ranges, vids) if ranges is not None else None
        common = is_common(con, expr, bounds)
        name = author.strip().lstrip("@")
        # a Twitch login is letters, digits and _; as a phrase on the author column it matches every message whose
        # author equals it (case aside) and maybe a few more, which the exact author filter then drops
        narrowed = f'({expr}) AND (author : "{name}")' if common and re.fullmatch(r"\w+", name) else None
        return {"expr": expr, "ranges": ranges, "bounds": bounds, "common": common, "narrowed": narrowed}

    def per_stream(con, plan: dict, vids: list[str], head: str, where: str, params, limit: int, offset: int,
                   filtered: bool) -> list:
        """One page of a common text's chat hits in stream order (`vids`), by time within a stream: each stream's
        matches are read from the search index between its chat id bounds, so a page costs a stream or two, not
        every match. Streams before the page are skipped by their match count (from the index alone when no author,
        id or first-message filter applies)."""
        expr, out = plan["expr"], []
        for vid in vids:
            if vid not in plan["ranges"]:
                continue
            lo, hi = plan["ranges"][vid]
            if offset:
                if filtered:
                    n = con.execute("SELECT COUNT(*) FROM chat_fts JOIN chat c ON c.id = chat_fts.rowid "
                                    "JOIN videos v ON v.id = c.video_id WHERE chat_fts MATCH ? AND chat_fts.rowid "
                                    f"BETWEEN ? AND ? AND c.video_id = ? {where}", (expr, lo, hi, vid, *params)).fetchone()[0]
                else:
                    n = fts_count(con, expr, lo, hi)
                if n <= offset:
                    offset -= n
                    continue
            out += con.execute(f"{head} WHERE chat_fts MATCH ? AND chat_fts.rowid BETWEEN ? AND ? AND c.video_id = ? "
                               f"{where} ORDER BY c.t, c.id LIMIT ? OFFSET ?",
                               (expr, lo, hi, vid, *params, limit - len(out), offset)).fetchall()
            offset = 0
            if len(out) >= limit:
                break
        return out

    def narrowed_execute(con, sql: str, plan: dict, where: str, params, extra=()):
        try:
            return con.execute(sql.format(where=where), (plan["narrowed"], *params, *extra)).fetchall()
        except sqlite3.OperationalError:
            return None

    @app.get("/api/search")
    def search(q: str = "", speaker: str = "", from_: str = Query("", alias="from"), to: str = "",
               include_media: int = 0, video: str = "", sort: str = "relevance",
               limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        if not q.strip():
            return {"hits": []}
        where, params = turn_filters(speaker, from_, to, include_media, video)
        order = SORTS[sort].format(t="t.start") if sort in SORTS else "bm25(turns_fts)"
        con = db()
        try:
            got = fts_execute(con, f"""
                SELECT t.id, t.video_id, t.start, t.speaker, t.is_media, {turn_cols},
                       snippet(turns_fts, 0, '[[', ']]', ' … ', 32) AS snippet, v.title, v.upload_date
                FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid JOIN videos v ON v.id = t.video_id
                WHERE turns_fts MATCH ? {where} ORDER BY {order} LIMIT ? OFFSET ?""",
                              q, (*params, limit, offset))
            return {"hits": rows(got)}
        finally:
            con.close()

    @app.get("/api/search/timeline")
    def search_timeline(q: str = "", speaker: str = "", author: str = "", user_id: str = "",
                        from_: str = Query("", alias="from"), to: str = "", include_media: int = 0, first_msg: int = 0):
        """Matches per stream, on stream (turns) and in chat, for the strip chart and the tab counts.
        Every stream in the date range is listed, with zeros, so gaps show on the chart."""
        if not admin:
            user_id = ""
        if not (q.strip() or author.strip() or user_id.strip()):
            return {"videos": [], "totals": {"stream": 0, "chat": 0}}
        con = db()
        try:
            dwhere, dparams = date_filters(from_, to, "")
            per = {r["id"]: {"video_id": r["id"], "title": r["title"], "upload_date": r["upload_date"], "stream": 0, "chat": 0}
                   for r in con.execute(f"SELECT v.id, v.title, v.upload_date FROM videos v WHERE 1=1{video_filter}{dwhere} "
                                        "ORDER BY v.upload_date, v.id", dparams)}
            if q.strip() and not (author.strip() or user_id.strip()):
                where, params = turn_filters(speaker, from_, to, include_media, "")
                for vid, n in fts_execute(con, f"""
                        SELECT t.video_id, COUNT(*) FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid
                        JOIN videos v ON v.id = t.video_id WHERE turns_fts MATCH ? {where} GROUP BY t.video_id""", q, tuple(params)):
                    if vid in per:
                        per[vid]["stream"] = n
            where, params = chat_filters(author, user_id, from_, to, first_msg, "")
            plan = common_plan(con, q, author, per) if q.strip() else None
            got = None
            if plan and plan["narrowed"]:
                got = narrowed_execute(con, """
                    SELECT c.video_id, COUNT(*) FROM chat_fts JOIN chat c ON c.id = chat_fts.rowid
                    JOIN videos v ON v.id = c.video_id WHERE chat_fts MATCH ? {where} GROUP BY c.video_id""",
                                       plan, where, params)
            elif plan and plan["common"] and plan["ranges"] is not None and not (user_id.strip() or first_msg):
                # count it stream by stream in the search index alone: the same counts, without a lookup per message
                got = counts_by_stream(con, plan, per)
            if got is None and q.strip():
                got = fts_execute(con, f"""
                    SELECT c.video_id, COUNT(*) FROM chat_fts JOIN chat c ON c.id = chat_fts.rowid
                    JOIN videos v ON v.id = c.video_id WHERE chat_fts MATCH ? {where} GROUP BY c.video_id""", q, tuple(params))
            elif got is None:
                got = con.execute(f"SELECT c.video_id, COUNT(*) FROM chat c JOIN videos v ON v.id = c.video_id "
                                  f"WHERE 1=1 {where} GROUP BY c.video_id", params).fetchall()
            for vid, n in got:
                if vid in per:
                    per[vid]["chat"] = n
            out = list(per.values())
            return {"videos": out, "totals": {"stream": sum(r["stream"] for r in out), "chat": sum(r["chat"] for r in out)}}
        finally:
            con.close()

    @app.get("/api/semantic")
    def semantic(q: str = "", mode: str = "hybrid", k: int = Query(15, ge=1, le=50)):
        index: Index = app.state.index
        index.reload()
        if not q.strip():
            return {"hits": []}
        if not len(index):
            raise HTTPException(503, "semantic index not built yet")
        if app.state.embedder is None:
            try:
                from search import Embedder
                app.state.embedder = Embedder(cfg)
            except Exception:
                raise HTTPException(503, "embedding model unavailable")
        qvec = app.state.embedder.query(q)
        con = db()
        try:
            found = index.semantic(qvec, k) if mode == "semantic" else hybrid(con, index, q, qvec, k)
            return {"hits": window_results(con, index, found)}
        finally:
            con.close()

    @app.get("/api/videos")
    def videos(from_: str = Query("", alias="from"), to: str = "", page: int = Query(1, ge=1)):
        where, params = "WHERE 1=1" + video_filter, []
        if _date(from_):
            where += " AND v.upload_date >= ?"
            params.append(_date(from_))
        if _date(to):
            where += " AND v.upload_date <= ?"
            params.append(_date(to))
        con = db()
        try:
            total = con.execute(f"SELECT COUNT(*) FROM videos v {where}", params).fetchone()[0]
            got = con.execute(f"SELECT v.id, v.title, v.upload_date, v.duration, v.embed_type FROM videos v {where} "
                              "ORDER BY v.upload_date DESC, v.id DESC LIMIT ? OFFSET ?", (*params, PAGE, (page - 1) * PAGE))
            return {"videos": rows(got), "page": page, "pages": max((total + PAGE - 1) // PAGE, 1), "total": total}
        finally:
            con.close()

    def get_video(con, vid: str):
        v = con.execute("SELECT * FROM videos v WHERE v.id=?" + video_filter, (vid,)).fetchone()
        if not v:
            raise HTTPException(404, "no such video")
        return v

    @app.get("/api/videos/{vid}")
    def video(vid: str):
        con = db()
        try:
            v = dict(get_video(con, vid))
            for k in ("transcript_hash", "chat_sig"):
                v.pop(k, None)
            turns = con.execute(f"SELECT t.id, t.start, t.end, t.speaker, t.is_media, t.text, {turn_cols} "
                                "FROM turns t WHERE t.video_id=? ORDER BY t.start", (vid,))
            return {"video": v, "turns": rows(turns),
                    "muted": [[r[0], r[1]] for r in con.execute("SELECT start, end FROM muted WHERE video_id=? ORDER BY start", (vid,))]}
        finally:
            con.close()

    @app.get("/api/videos/{vid}/chat_stats")
    def chat_stats(vid: str):
        con = db()
        try:
            get_video(con, vid)
            if not admin:
                got = rows(con.execute("SELECT minute, msgs, distinct_chatters, first_msg_share, top_terms "
                                       "FROM chat_minutes WHERE video_id=? ORDER BY minute", (vid,)))
                for r in got:
                    r["top_terms"] = json.loads(r["top_terms"] or "[]")
                return {"minutes": got}
            anchors, per = Anchors.load(con, vid), defaultdict(lambda: [0, set(), 0])
            for r in con.execute("SELECT t, user_id, first_msg FROM chat WHERE video_id=? AND kind='msg'", (vid,)):
                t = anchors.to_transcript(r["t"])
                if t is not None and t >= 0:
                    m = per[int(t // 60)]
                    m[0] += 1
                    m[1].add(r["user_id"])
                    m[2] += 1 if r["first_msg"] else 0
            return {"minutes": [{"minute": k, "msgs": m[0], "distinct_chatters": len(m[1]),
                                 "first_msg_share": round(m[2] / m[0], 4), "top_terms": []} for k, m in sorted(per.items())]}
        finally:
            con.close()

    @app.get("/api/videos/{vid}/chat")
    def chat(vid: str, start: float = 0, end: float = 60):
        end = min(end, start + 600)
        con = db()
        try:
            get_video(con, vid)
            if not admin:
                return {"messages": with_flags(vid, rows(con.execute(
                    "SELECT id, t, author, badges, first_msg, subscriber, text, deleted, kind FROM chat "
                    "WHERE video_id=? AND t >= ? AND t < ? ORDER BY t, id", (vid, start, end))))}
            out = []
            for lo, hi, off in Anchors.load(con, vid).chat_ranges(start, end):
                for r in con.execute("SELECT id, t, user_id, author, badges, first_msg, returning_chatter, subscriber, text, "
                                     "deleted, kind, source FROM chat WHERE video_id=? AND t >= ? AND t < ? ORDER BY t, id",
                                     (vid, lo, hi)):
                    d = dict(r)
                    d["t"] = round(d["t"] - off, 3)
                    out.append(d)
            return {"messages": with_flags(vid, out)}
        finally:
            con.close()

    @app.get("/api/chat/search")
    def chat_search(q: str = "", author: str = "", user_id: str = "", from_: str = Query("", alias="from"), to: str = "",
                    first_msg: int = 0, video: str = "", sort: str = "",
                    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        if not admin:
            user_id = ""
        if not (q.strip() or author.strip() or user_id.strip()):
            return {"hits": []}
        where, params = chat_filters(author, user_id, from_, to, first_msg, video)
        extra = ", c.user_id, c.source" if admin else ""
        # text search ranks by relevance unless a time order is asked for; author-only lists run newest first
        order = SORTS[sort].format(t="c.t") if sort in SORTS else ("bm25(chat_fts)" if q.strip() else SORTS["newest"].format(t="c.t"))
        con = db()
        common = False
        try:
            if q.strip():
                head = f"""
                    SELECT c.id, c.video_id, c.t, c.author, c.badges, c.first_msg, c.deleted, c.kind{extra},
                           snippet(chat_fts, 0, '[[', ']]', ' … ', 32) AS snippet, v.title, v.upload_date
                    FROM chat_fts JOIN chat c ON c.id = chat_fts.rowid JOIN videos v ON v.id = c.video_id"""
                dwhere, dparams = date_filters(from_, to, video)
                vids = [r[0] for r in con.execute(f"SELECT v.id FROM videos v WHERE 1=1{video_filter}{dwhere} "
                                                  "ORDER BY v.upload_date DESC, v.id DESC", dparams)]
                plan = common_plan(con, q, author, vids)
                common = plan["common"]
                # with a date or stream filter, only the search index entries around those streams' chat are read
                # (the same rows come out: no message outside that span belongs to those streams)
                span, sparams = ("", ())
                if dwhere and plan["bounds"] is not None:
                    span, sparams = " AND chat_fts.rowid BETWEEN ? AND ?", plan["bounds"]
                got = None
                if not common:
                    got = fts_execute(con, f"{head} WHERE chat_fts MATCH ?{span} {where} ORDER BY {order} LIMIT ? OFFSET ?",
                                      q, (*sparams, *params, limit, offset))
                else:
                    # common text (kekw): newest first unless oldest is asked for, never ranked, because ranking
                    # means scoring every one of up to a million matches
                    tsort = sort if sort in SORTS else "newest"
                    if plan["narrowed"]:
                        got = narrowed_execute(con, f"{head} WHERE chat_fts MATCH ?{span} {{where}} ORDER BY "
                                               f"{SORTS[tsort].format(t='c.t, c.id')} LIMIT ? OFFSET ?",
                                               plan, where, (*sparams, *params), (limit, offset))
                    elif plan["ranges"] is not None:
                        ordered = vids if tsort == "newest" else vids[::-1]
                        got = per_stream(con, plan, ordered, head, where, params, limit, offset,
                                         filtered=bool(author.strip() or user_id.strip() or first_msg))
                    if got is None:
                        got = fts_execute(con, f"{head} WHERE chat_fts MATCH ?{span} {where} ORDER BY "
                                          f"{SORTS[tsort].format(t='c.t, c.id')} LIMIT ? OFFSET ?",
                                          q, (*sparams, *params, limit, offset))
            else:
                got = con.execute(f"""
                    SELECT c.id, c.video_id, c.t, c.author, c.badges, c.first_msg, c.deleted, c.kind{extra},
                           c.text AS snippet, v.title, v.upload_date
                    FROM chat c JOIN videos v ON v.id = c.video_id
                    WHERE 1=1 {where} ORDER BY {order} LIMIT ? OFFSET ?""",
                                  (*params, limit, offset)).fetchall()
            out = rows(got)
            if admin:   # archive chat is on the chat clock; report transcript-clock time
                cache = {}
                for r in out:
                    a = cache.get(r["video_id"]) or cache.setdefault(r["video_id"], Anchors.load(con, r["video_id"]))
                    r["chat_t"], r["t"] = r["t"], a.to_transcript(r["t"])
            # order: how the hits are sorted; common: the text matched too many messages to rank them by relevance
            return {"hits": out, "common": common,
                    "order": sort if sort in SORTS else ("relevance" if q.strip() and not common else "newest")}
        finally:
            con.close()

    reels = P(cfg, "reels") if "reels" in cfg.get("paths", {}) else None
    flags_db = chatflags.db_path(cfg)

    def with_flags(vid: str, msgs: list[dict]) -> list[dict]:
        """Claude's archive-wide chat check (chatflags.py): a 'flag' on each message it flagged (fingerprint-matched)."""
        got = chatflags.flags_for(flags_db, [{**m, "video_id": vid} for m in msgs if m.get("kind") == "msg"])
        for m in msgs:
            if m["id"] in got:
                m["flag"] = got[m["id"]]
        return msgs

    feat_dir = P(cfg, "features") if "features" in cfg.get("paths", {}) else None

    def feature_file(p: Path):
        if feat_dir is None or not p.is_file():
            raise HTTPException(404, "not built yet")
        return FileResponse(p, media_type="application/json", headers={"Cache-Control": "no-cache"})

    @app.get("/api/features/{name}")
    def feature(name: str):
        """Spotlight (stories), Chat vs Hasan, approved Receipts and the quiz pool, as built by features.py, and the
        home page's latest-stream section, built by latest.py, and the live draft transcript (live.json, written by the
        PC's live_pc.py while a stream is on; 2026-12-04)."""
        if name not in ("stories", "chatvs", "receipts", "quiz", "timelines", "latest", "live"):
            raise HTTPException(404, "not found")
        return feature_file(feat_dir / f"{name}.json" if feat_dir else Path("-"))

    @app.get("/api/features/story/{sid}")
    def feature_story(sid: str):
        if not re.fullmatch(r"[0-9a-f]{10}", sid):
            raise HTTPException(404, "not found")
        return feature_file(feat_dir / "stories" / f"{sid}.json" if feat_dir else Path("-"))

    def preview_page(request: Request, title: str, desc: str, target: str) -> HTMLResponse:
        """A tiny page with link-preview tags (Reddit, Discord, X read these; they don't run JavaScript) that sends a
        person on to the real page."""
        desc = (desc[:297] + "...") if len(desc) > 300 else desc
        e = lambda t: html_escape(t, quote=True)
        url = str(request.url)
        return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title><meta name="description" content="{e(desc)}">
<meta property="og:type" content="article"><meta property="og:site_name" content="The Hasan Project">
<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(desc)}">
<meta property="og:url" content="{e(url)}"><meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{e(title)}"><meta name="twitter:description" content="{e(desc)}">
<meta http-equiv="refresh" content="0; url={e(target)}"><link rel="canonical" href="{e(url)}">
</head><body><p><a href="{e(target)}">{e(title)}</a></p></body></html>""")

    @app.get("/s/{kind}/{item}")
    def share_feature(kind: str, item: str, request: Request):
        """Share links for a Spotlight story, a receipt or a Chat vs Hasan moment."""
        if feat_dir is None or not re.fullmatch(r"[0-9a-f]{6,16}", item):
            raise HTTPException(404, "not found")
        if kind == "story":
            d = features.load_json(feat_dir / "stories" / f"{item}.json", None)
            if not d:
                raise HTTPException(404, "not found")
            mins = sum(d["hasan_days"].values())
            reddit = sum(d["reddit_days"].values())
            badge = {"blindspot": "Blindspot: ", "late": "Covered late: ", "stream_focus": "Stream focus: "}.get(d.get("badge") or "", "")
            ev = d.get("evidence") if d.get("badge") in ("blindspot", "late") else None
            if ev:      # the checked numbers: comments in its threads where they exist, distinct posts, his minutes
                vol = (f"{ev['comments']:,} comments across {ev['posts']:,} distinct posts" if ev.get("comments")
                       else f"{ev['posts']:,} distinct posts")
                body = (f"Reddit (r/news, r/politics, r/worldnews, r/LivestreamFail): {vol}. Hasan: "
                        f"{round(ev['hasan_minutes'])} min on those days. {d['summary']}")
            else:
                body = (f"Hasan: about {round(mins)} min on stream. Reddit: {reddit:,} posts and comments across "
                        f"{len(d['by_sub'])} subreddits. {d['summary']}")
            return preview_page(request, f"{badge}{d['title']}", body, f"/spotlight.html?story={item}")
        if kind == "receipt":
            r = next((x for x in features.load_json(feat_dir / "receipts.json", {}).get("receipts", []) if x["id"] == item), None)
            if not r:
                raise HTTPException(404, "not found")
            return preview_page(request, f"Receipt: {r['title']}",
                                f"{r['a']['date']}: “{r['a']['quote']}”  {r['b']['date']}: “{r['b']['quote']}”",
                                f"/receipts.html?r={item}")
        if kind == "moment":
            m = next((x for x in features.load_json(feat_dir / "chatvs.json", {}).get("moments", []) if x["id"] == item), None)
            if not m:
                raise HTTPException(404, "not found")
            return preview_page(request, f"Chat vs Hasan: {m['title']}",
                                f"{m['date']}. Hasan: {m['hasan_said']} Chat: {m['chat_said']}", f"/chatvs.html?m={item}")
        raise HTTPException(404, "not found")

    if admin:
        @app.get("/api/review/receipts")
        def review_receipts():
            """The receipts queue: everything the checks found, for the owner to approve or reject (admin only)."""
            q = features.load_json(features.queue_path(cfg), {})
            return {"receipts": sorted(q.values(), key=lambda r: (r["status"] != "pending", r["found"]), reverse=False)}

        @app.post("/api/review/receipts/{rid}")
        async def review_receipt(rid: str, request: Request):
            body = await request.json()
            try:
                return features.decide(cfg, rid, str(body.get("decision", "")), str(body.get("note", "")))
            except KeyError:
                raise HTTPException(404, "no such receipt")
            except ValueError as e:
                raise HTTPException(400, str(e))

    @app.get("/api/trophies/{week}")
    def week_trophies(week: str):
        """The week's most antisemitic / most hateful chatters by flagged messages mods left up (chatflags.trophies)."""
        try:
            chatflags.week_days(week)              # a real date that is a Sunday, or 404
        except ValueError:
            raise HTTPException(404, "not found")
        con = db()
        try:
            return chatflags.trophies(flags_db, con, week, chatflags.settings(cfg))
        finally:
            con.close()

    @app.get("/api/chat/author.csv")
    def author_csv(author: str = Query(..., min_length=1, max_length=40)):
        """Every published message by one chatter, as CSV (with Claude's flag, if any, and a watch link)."""
        import csv
        import io
        con = db()
        try:
            got = rows(con.execute(
                "SELECT c.id, c.video_id, c.t, c.author, c.text, c.deleted, c.kind, v.title, v.upload_date FROM chat c "
                "JOIN videos v ON v.id = c.video_id WHERE c.author = ? COLLATE NOCASE AND c.kind = 'msg' "
                "ORDER BY v.upload_date, c.t LIMIT 100000", (author,)))
        finally:
            con.close()
        if not got:
            raise HTTPException(404, "no messages from that chatter")
        flags = chatflags.flags_for(flags_db, got)

        def cell(v):                               # no spreadsheet formulas from chat text (=, +, -, @ ...)
            v = "" if v is None else str(v)
            return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["date", "stream", "time", "author", "message", "deleted_by_mods", "flag", "flag_reason", "link"])
        for r in got:
            d, t, f = r["upload_date"] or "", int(r["t"] or 0), flags.get(r["id"]) or {}
            w.writerow([f"{d[:4]}-{d[4:6]}-{d[6:]}", cell(r["title"]), f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}",
                        cell(r["author"]), cell(r["text"]), "yes" if r["deleted"] else "", f.get("category", ""),
                        cell(f.get("why", "")), f"/watch.html?v={r['video_id']}&t={max(t - 5, 0)}"])
        safe = re.sub(r"[^A-Za-z0-9_]", "_", author)[:40]
        return HTMLResponse(buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": f"attachment; filename=chat-{safe}.csv"})

    @app.get("/api/reels")
    def reel_list():
        if reels is None or not reels.is_dir():
            return {"weeks": []}
        out = []
        for p in sorted(reels.glob("????-??-??.json"), reverse=True):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"week": r["week"], "week_end": r["week_end"], "clips": len(r["clips"]),
                        "streams": len(r["streams"]), "generated_at": r["generated_at"]})
        return {"weeks": out}

    def load_reel(week: str) -> dict | None:
        if reels is None or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", week) or not (reels / f"{week}.json").is_file():
            return None
        try:
            r = feedback.apply_corrections(cfg, json.loads((reels / f"{week}.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None
        # egregious.py: a false claim the archive shows he knew better about (owner, 2026-12-17). Marked only while
        # the check's verdict is still false (a correction or withdrawal drops it) and only with verified evidence
        try:
            eg = json.loads((reels / "egregious.json").read_text(encoding="utf-8")).get("checks", {})
        except (OSError, ValueError, AttributeError):
            eg = {}
        return egregious.attach(r, eg)

    flag_hits: dict[str, deque] = defaultdict(deque)

    @app.get("/api/flag_reasons")
    def flag_reasons():
        return {"reasons": feedback.REASONS}

    @app.post("/api/flags")
    async def add_flag(request: Request):
        ip = request.client.host if request.client else "?"
        fwd = request.headers.get("x-forwarded-for")
        if fwd and ip in ("127.0.0.1", "::1"):
            ip = fwd.split(",")[-1].strip()
        now, q = time.monotonic(), flag_hits[ip]          # 10 reports an hour per visitor; nothing is stored about them
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= 10:
            raise HTTPException(429, "too many reports; try again later")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "send JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        week, item, kind = str(body.get("week", "")), str(body.get("item", "")), str(body.get("kind", ""))
        reason, note = str(body.get("reason", "")), str(body.get("note", ""))[:1000]
        reel = load_reel(week)
        if reel is None or kind not in ("clip", "fact") or reason not in feedback.REASONS:
            raise HTTPException(400, "unknown week, kind or reason")
        items = reel["clips"] if kind == "clip" else reel["fact_checks"]
        if item not in {x["id"] for x in items}:
            raise HTTPException(400, "unknown item")
        q.append(now)
        feedback.add_flag(cfg, week, item, kind, reason, note)
        return {"ok": True}

    if admin:
        @app.get("/api/flags")
        def list_flags(all: int = 0):
            out = feedback.list_flags(cfg, bool(all))
            cache: dict = {}
            for f in out:     # attach what was reported, for the review page
                r = cache.get(f["week"]) or cache.setdefault(f["week"], load_reel(f["week"]) or {})
                items = (r.get("clips") if f["kind"] == "clip" else r.get("fact_checks")) or []
                f["subject"] = next((x for x in items if x["id"] == f["item"]), None)
            return {"flags": out, "reasons": feedback.REASONS}

        @app.post("/api/flags/{flag_id}/resolve")
        async def resolve_flag(flag_id: int, request: Request):
            body = await request.json()
            try:
                return feedback.resolve(cfg, flag_id, str(body.get("action", "")), str(body.get("text", ""))[:1000])
            except KeyError:
                raise HTTPException(404, "no such report")
            except ValueError as e:
                raise HTTPException(400, str(e))

    @app.get("/api/trends")
    def trends():
        """Per week, from the served reels (corrections applied): clips and false/misleading claims per 10 stream-hours,
        worst and mean severity, verdict counts. Per-hour rates make weeks with long and short streams comparable."""
        out = []
        if reels is None or not reels.is_dir():
            return {"weeks": out}
        con = db()
        try:
            for p in sorted(reels.glob("????-??-??.json")):
                r = load_reel(p.stem)
                if r is None:
                    continue
                ids = [x["video_id"] for x in r.get("streams", [])]
                secs = sum(row[0] or 0 for row in con.execute(
                    f"SELECT duration FROM videos WHERE id IN ({','.join('?' * len(ids))})", ids)) if ids else 0
                hours = secs / 3600
                sev = [c["severity"] for c in r["clips"]]
                fc = r.get("fact_checks") or []
                verdicts = {v: sum(1 for f in fc if f["verdict"] == v)
                            for v in ("false", "misleading", "unsupported", "mostly_accurate", "accurate")}
                per10 = lambda n: round(n / hours * 10, 2) if hours else None
                out.append({"week": r["week"], "week_end": r["week_end"], "streams": len(ids), "hours": round(hours, 1),
                            "clips": len(sev), "clips_per_10h": per10(len(sev)),
                            "max_severity": max(sev) if sev else None,
                            "mean_severity": round(sum(sev) / len(sev), 1) if sev else None,
                            "checked": len(fc), **verdicts,
                            "false_or_misleading_per_10h": per10(verdicts["false"] + verdicts["misleading"]),
                            "withdrawn": r.get("withdrawn", 0)})
        finally:
            con.close()
        return {"weeks": out}

    @app.get("/api/factchecks")
    def factchecks():
        """Every week's fact-checks added up: totals by verdict and topic, and per week."""
        verdicts = ["false", "misleading", "unsupported", "mostly_accurate", "accurate"]
        total, topics, weeks = {v: 0 for v in verdicts}, {}, []
        if reels is not None and reels.is_dir():
            for p in sorted(reels.glob("????-??-??.json")):
                r = load_reel(p.stem)
                if r is None:
                    continue
                fs = r.get("fact_checks") or []
                row = {"week": r["week"], **{v: 0 for v in verdicts}}
                for f in fs:
                    v = f.get("verdict")
                    if v not in total:
                        continue
                    total[v] += 1
                    row[v] += 1
                    topics.setdefault(f.get("topic", "other"), {x: 0 for x in verdicts})[v] += 1
                if fs:
                    weeks.append(row)
        return {"verdicts": verdicts, "total": total, "by_topic": topics, "weeks": weeks}

    reports = P(cfg, "reports") if "reports" in cfg.get("paths", {}) else None
    REPORT_VERDICTS = ["false", "misleading", "unsupported", "mostly_accurate", "accurate", "not_checkable"]

    EVERY = "every-stream"

    def stream_fact_items() -> tuple[list[dict], list[str]]:
        """Every fact-check the weekly reels hold, in the standing reports' item shape (section = its topic), and the
        weeks that have any, newest first."""
        items, weeks = [], []
        if reels is not None and reels.is_dir():
            for p in sorted(reels.glob("????-??-??.json"), reverse=True):
                r = load_reel(p.stem)
                if not r:
                    continue
                fs = r.get("fact_checks") or []
                if fs:
                    weeks.append(r["week"])
                for f in fs:
                    if f.get("verdict") not in REPORT_VERDICTS:
                        continue
                    items.append({"id": f.get("id"), "verdict": f["verdict"], "section": f.get("topic") or "other",
                                  "what_he_said": f.get("claim", ""), "quote": f.get("quote", ""),
                                  "finding": f.get("correction") or f.get("explanation") or "",
                                  "vid": f.get("video_id"), "t": f.get("t", 0), "date": f.get("date"),
                                  "title": f.get("stream_title"), "sources": f.get("sources") or [],
                                  "importance": f.get("importance")})
        return items, weeks

    def every_stream_report() -> dict | None:
        """Every fact-check the weekly reels hold (each stream's claims), as one report in the standing reports' shape."""
        items, weeks = stream_fact_items()
        if not items:
            return None
        topics = sorted({x["section"] for x in items})
        return {"id": EVERY, "title": "Every stream", "subtitle": "Every factual claim checked, stream by stream",
                "period": f"weeks of {weeks[-1]} to {weeks[0]}", "checked_on": weeks[0],
                "method": "Each stream's transcript is read by Claude, which lists the factual claims Hasan states as "
                          "fact; each is checked with web search as of the day he said it. Verdicts assess accuracy "
                          "only. The same checks appear week by week on the Weekly page.",
                "sections": [{"key": t, "title": t.replace("_", " ").capitalize()} for t in topics],
                "items": items, "counts": {v: sum(1 for x in items if x["verdict"] == v) for v in REPORT_VERDICTS}}

    OLDER = "older-streams"

    def older_report() -> dict | None:
        """The older streams' fact-checks (pipeline/older_facts.py writes it, a few a day), in the reports' shape."""
        try:
            r = json.loads((reels / "older-facts.json").read_text(encoding="utf-8")) if reels is not None else None
        except (OSError, ValueError):
            return None
        if not r or not r.get("items"):
            return None
        r["counts"] = {v: sum(1 for x in r["items"] if x.get("verdict") == v) for v in REPORT_VERDICTS}
        return r

    def load_report(rid: str) -> dict | None:
        if rid == EVERY:
            return every_stream_report()
        if rid == OLDER:
            return older_report()
        if reports is None or not re.fullmatch(r"[a-z0-9-]{1,60}", rid) or not (reports / f"{rid}.json").is_file():
            return None
        try:
            r = json.loads((reports / f"{rid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        # the report keeps growing: stream fact-checks that report_tags.py placed in it, dated after its own last
        # item (its own items already cover the streams before that)
        try:
            tags = json.loads((reels / "report_tags.json").read_text(encoding="utf-8")).get("tags", {}) if reels else {}
        except (OSError, ValueError):
            tags = None                                      # no tagging run yet: the report is as it was made
        own_through = max((x.get("date") or "" for x in r.get("items", [])), default="")
        r["own_through"], r["through"], r["ongoing"] = own_through, own_through, tags is not None
        if tags:
            keys = {s["key"] for s in r.get("sections", [])}
            for x in stream_fact_items()[0]:
                sec = (tags.get(x["id"]) or {}).get(rid)
                if sec in keys and (x.get("date") or "") > own_through:
                    r["items"].append({**x, "section": sec, "repeats": 0, "from_stream_check": True})
                    r["through"] = max(r["through"], x["date"])
        r["counts"] = {v: sum(1 for x in r.get("items", []) if x.get("verdict") == v) for v in REPORT_VERDICTS}
        return r

    @app.get("/api/reports")
    def report_list():
        """Standing fact-check reports (one topic across every stream), newest first."""
        out = []
        if reports is not None and reports.is_dir():
            for p in reports.glob("*.json"):
                r = load_report(p.stem)
                if r:
                    out.append({k: r.get(k) for k in ("id", "title", "subtitle", "checked_on", "period", "counts")}
                               | {"checked": len(r.get("items", []))})
        out.sort(key=lambda r: r["id"])
        out.sort(key=lambda r: r["checked_on"] or "", reverse=True)
        older = older_report()               # then the older streams' (YouTube re-uploads), after the standing ones
        if older:
            out.append({k: older.get(k) for k in ("id", "title", "subtitle", "checked_on", "period", "counts")}
                       | {"checked": len(older["items"])})
        every = every_stream_report()        # every stream's fact-checks first: the page opens on them
        if every:
            out.insert(0, {k: every[k] for k in ("id", "title", "subtitle", "checked_on", "period", "counts")}
                       | {"checked": len(every["items"])})
        return {"reports": out}

    @app.get("/api/status")
    def status():
        """What every part of the site is current through, worked out live from the files the jobs write, so nothing
        here can itself go stale. state: current (covers the newest stream), working (a job is catching up), or
        snapshot (made once, not refreshed). Shown in every page's footer and on the About page."""
        def mtime(p) -> str | None:
            try:
                return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(Path(p).stat().st_mtime))
            except OSError:
                return None

        def item(key, label, page, updated, through, state, note=""):
            return {"key": key, "label": label, "page": page, "updated": updated, "through": through, "state": state,
                    "note": note}

        con = db()
        try:
            row = con.execute("SELECT id, title, upload_date FROM videos ORDER BY upload_date DESC, id DESC LIMIT 1").fetchone()
            n_streams = con.execute("SELECT count(*) FROM videos").fetchone()[0]
        finally:
            con.close()
        newest = row["upload_date"] if row else None
        state = lambda through: "current" if through and newest and through >= newest else "working"
        published = mtime(db_path)
        items = [item("streams", "Streams, transcripts and search", "videos.html", published, newest, "current",
                      f"{n_streams} streams")]
        try:
            latest = json.loads((feat_dir / "latest.json").read_text(encoding="utf-8"))
            items.append(item("latest", "Home page: latest stream", "/", mtime(feat_dir / "latest.json"),
                              latest.get("upload_date"), state(latest.get("upload_date"))))
        except (OSError, ValueError, TypeError):
            items.append(item("latest", "Home page: latest stream", "/", None, None, "working"))
        reel, files = None, sorted(reels.glob("????-??-??.json"), reverse=True) if reels is not None and reels.is_dir() else []
        for p in files:
            reel = load_reel(p.stem)
            if reel:
                break
        if reel:
            through = max((v.get("date") or "" for v in reel.get("streams", [])), default=None)
            n = len(reel.get("fact_checks") or [])
            updated = mtime(reels / f"{reel['week']}.json")
            items.append(item("weekly", "Weekly: clips and chat", "reel.html", updated, through, state(through),
                              f"week of {reel['week']}, {len(reel.get('clips') or [])} clips"))
            items.append(item("factchecks", "Fact-checks: every stream", "factchecks.html", updated, through,
                              state(through), f"{n} checked in the week of {reel['week']}"))
        else:
            items.append(item("weekly", "Weekly: clips and chat", "reel.html", None, None, "working"))
        try:                                    # reel.py lowfill: older streams' lower-importance claims
            lf = json.loads((reels / "lowfill.json").read_text(encoding="utf-8")) if reels is not None else None
        except (OSError, ValueError):
            lf = None
        if isinstance(lf, dict):
            left = int(lf.get("remaining") or 0)
            note = f"{int(lf.get('checked') or 0):,} checked, {left:,} left" if left else                 f"all {int(lf.get('checked') or 0):,} checked"
            if left and lf.get("last_result") not in (None, "ok"):
                note += f" ({lf['last_result']})"
            items.append(item("lowfill", "Fact-checks: lower-importance claims of older streams", "factchecks.html",
                              lf.get("updated"), None if left else newest, "working" if left else "current", note))
        try:                                    # the chat check works newest day first: what is left is the backlog
            fcon = sqlite3.connect(f"file:{flags_db}?mode=ro", uri=True)
            try:
                left, oldest = fcon.execute(
                    "SELECT count(*), max(day) FROM cands WHERE fp NOT IN (SELECT fp FROM checked) "
                    "AND fp NOT IN (SELECT fp FROM failed)").fetchone()
                through = fcon.execute("SELECT max(day) FROM cands").fetchone()[0]
            finally:
                fcon.close()
            done = not left or (newest and oldest and oldest < chatflags.week_days(chatflags.week_of(newest))[0])
            items.append(item("chat", "Chat check: hateful messages flagged in stream chat", "videos.html", mtime(flags_db),
                              through if not left else None, "current" if done and state(through) == "current" else "working",
                              f"{left:,} messages still to check" if left else "all chat checked"))
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            pass
        if feat_dir is not None:
            for key, label, page, name in (("spotlight", "Spotlight", "spotlight.html", "stories.json"),
                                           ("receipts", "Receipts", "receipts.html", "receipts.json")):
                up = mtime(feat_dir / name)             # rebuilt nightly: current once built after the last publish
                items.append(item(key, label, page, up, newest if up and published and up >= published else None,
                                  "current" if up and published and up >= published else "working"))
        if reports is not None and reports.is_dir():
            for p in sorted(reports.glob("*.json")):
                r = load_report(p.stem)
                if r:
                    if not r.get("ongoing"):
                        items.append(item(f"report-{r['id']}", f"Fact-checks: {r['title']}", f"factchecks.html?r={r['id']}",
                                          r.get("checked_on"), None, "snapshot", r.get("period") or ""))
                        continue
                    added = sum(1 for x in r["items"] if x.get("from_stream_check"))
                    # tagged right after each stream's fact-checks, so it is as current as they are
                    tagged = mtime(reels / "report_tags.json")
                    through = max((v.get("date") or "" for v in (reel or {}).get("streams", [])), default=None)
                    if reel and (tagged or "") < (mtime(reels / f"{reel['week']}.json") or ""):
                        through = r.get("through")           # the newest fact-checks are not tagged yet
                    items.append(item(f"report-{r['id']}", f"Fact-checks: {r['title']}", f"factchecks.html?r={r['id']}",
                                      tagged, through, state(through), f"{len(r['items'])} claims, {added} added from new streams"))
        # Claude unavailable (pipeline/claude_gate.py: out of usage or logged out): the sections Claude writes keep
        # their last results, and a section that is behind says its new results are pending instead of "catching up".
        # Only the date is shown, never the error text.
        paused = None
        try:
            import claude_gate
            cs = claude_gate.read()
            if not cs.get("available", True) and cs.get("since"):
                paused = str(cs["since"])[:10]
        except Exception:  # noqa: BLE001
            pass
        if paused:
            for x in items:
                if x["state"] == "working" and (x["key"] in CLAUDE_SECTIONS or x["key"].startswith("report-")):
                    x["state"] = "paused"
                    x["note"] = ((x["note"] + "; ") if x["note"] else "") + \
                        f"new results are pending (the automatic checks are paused since {paused})"
        return JSONResponse({"newest_stream": dict(row) if row else None, "published": published, "items": items,
                             "behind": sum(1 for x in items if x["state"] in ("working", "paused")),
                             "paused_since": paused},
                            headers={"Cache-Control": "no-cache"})

    @app.get("/api/reports/{rid}")
    def report(rid: str):
        r = load_report(rid)
        if r is None:
            raise HTTPException(404, "no such report")
        ids = sorted({x["vid"] for x in r.get("items", []) if x.get("vid")})
        if ids:
            con = db()
            try:
                titles = dict(con.execute(f"SELECT id, title FROM videos WHERE id IN ({','.join('?' * len(ids))})", ids))
            finally:
                con.close()
            for x in r["items"]:
                x["title"] = titles.get(x.get("vid"))
        return r

    @app.get("/api/reels/{week}")
    def reel_week(week: str):
        r = load_reel(week)
        if r is None:
            raise HTTPException(404, "no reel for that week")
        return r

    @app.get("/api/speakers")
    def speakers():
        con = db()
        try:
            if admin:
                return {"speakers": [r[0] for r in con.execute("SELECT DISTINCT speaker FROM turns ORDER BY 1")]}
            return {"speakers": [r[0] for r in con.execute("SELECT name FROM speakers ORDER BY 1")]}
        finally:
            con.close()

    if admin:
        @app.get("/api/export")
        def export(video_id: str = "", from_: str = Query("", alias="from"), to: str = "", format: str = "jsonl"):
            if format != "jsonl":
                raise HTTPException(400, "only format=jsonl is supported")
            where, params = "WHERE 1=1", []
            if video_id:
                where += " AND c.video_id = ?"
                params.append(video_id)
            if _date(from_):
                where += " AND v.upload_date >= ?"
                params.append(_date(from_))
            if _date(to):
                where += " AND v.upload_date <= ?"
                params.append(_date(to))

            def gen():
                con = db()
                try:
                    for r in con.execute(f"""
                            SELECT c.video_id, v.upload_date, v.stream_start_unix, c.t, c.user_id, c.author, c.text, c.deleted,
                                   c.kind, c.badges, c.first_msg, c.returning_chatter, c.subscriber, c.source
                            FROM chat c JOIN videos v ON v.id = c.video_id {where} ORDER BY c.video_id, c.t""", params):
                        d = dict(r)
                        d["ts"] = (d["stream_start_unix"] + d["t"]) if d["stream_start_unix"] else None
                        yield json.dumps(d, ensure_ascii=False) + "\n"
                finally:
                    con.close()
            return StreamingResponse(gen(), media_type="application/x-ndjson",
                                     headers={"Content-Disposition": "attachment; filename=chat-export.jsonl"})

    @app.get("/r/{week}/{item}")
    def share(week: str, item: str, request: Request):
        """Share link for one reel clip or fact-check: a page with link-preview tags that opens it on reel.html."""
        r = load_reel(week)
        if r is None or not re.fullmatch(r"[cf]-[A-Za-z0-9_-]{1,64}-\d{1,6}", item):
            raise HTTPException(404, "not found")
        kind = "clip" if item[0] == "c" else "fact"
        items = r["clips"] if kind == "clip" else r["fact_checks"]
        pos = next((i for i, x in enumerate(items) if x["id"] == item), None)
        if pos is None:
            raise HTTPException(404, "not found (it may have been withdrawn after review)")
        x = items[pos]
        day = f"{x['date'][:4]}-{x['date'][4:6]}-{x['date'][6:]}"
        if kind == "clip":
            title = f"{x['title']} ({x['severity']}/10)"
            desc = f"{day}: {x['summary']} Context: {x['nuance']}"
            target = f"/reel.html?week={week}&clip={pos + 1}"
        else:
            verdict = x["verdict"].replace("_", " ").capitalize()
            title = f"{verdict}: {x['claim']}"
            desc = f"{day}. Hasan: \u201c{x['quote']}\u201d. {x['correction'] or x['explanation']}"
            target = f"/reel.html?week={week}&view=facts&item={item}"
        if x.get("review_note"):
            desc = f"Corrected: {x['review_note']['text']} " + desc
        desc = (desc[:297] + "...") if len(desc) > 300 else desc
        e = lambda t: html_escape(t, quote=True)
        url = str(request.url)
        page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(desc)}">
<meta property="og:type" content="article"><meta property="og:site_name" content="VOD archive · weekly reel">
<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(desc)}">
<meta property="og:url" content="{e(url)}"><meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{e(title)}"><meta name="twitter:description" content="{e(desc)}">
<meta http-equiv="refresh" content="0; url={e(target)}"><link rel="canonical" href="{e(url)}">
</head><body><p><a href="{e(target)}">{e(title)}</a></p>
<p>Picked and described by Claude (AI) from machine-made transcripts.</p></body></html>"""
        return HTMLResponse(page)

    voicetest.add_routes(app, cfg)   # the owner's private voice test (/voice-test/<token>/); 404 without its token

    @app.get("/{path:path}")
    def static(path: str):
        path = path or "thisweek.html"      # the landing page is the "This week" feed; the weekly reel reel.html, search index.html
        for base in static_dirs:
            target = (base / path).resolve()
            if target.is_file() and base.resolve() in target.parents:
                # no-cache: browsers and Cloudflare must revalidate (cheap, ETag) so a deploy shows at once;
                # Cloudflare otherwise keeps .css/.js for 4 hours and pairs new pages with old styles
                return FileResponse(target, headers={"Cache-Control": "no-cache"})
        raise HTTPException(404, "not found")

    return app
