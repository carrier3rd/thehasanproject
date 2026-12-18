"""Featured content for the public site: Spotlight (topic timelines against Reddit), Receipts, Chat vs Hasan, the quiz.

  status    what has been done and what is waiting
  topics    pass A: for each 2-hour part of a stream, Claude lists the stories Hasan talked about, roughly how long,
            the positions he stated (exact quotes) and a few lines that stand on their own. Newest streams first.
  stories   pass B: groups those topic labels, and the week's top Reddit posts, into stories with search keywords
  reddit    free, local: counts Reddit posts and comments that match each story, per subreddit and day
  receipts  themes: Claude (Sonnet) groups the stories into recurring themes, so positions on the same long-running
            question from different weeks and different stories meet. Pass C: per story and per theme (all its
            positions from every week, split evenly over several requests when there are many), Claude looks for
            pairs of his positions that conflict; pass D (high effort, with the transcript around both quotes)
            confirms or rejects each pair. Confirmed pairs are published on the next publish (owner's decision,
            2026-11-29: no manual approval); rejected ones never are.
            `receipts reject ID` pulls one down (gone on the next publish), `receipts reset ID` hands it back
            to the check's verdict, `receipts approve ID` publishes one the check rejected.
  chatvs    free candidate minutes (pushback words in chat, mass deletions), then Claude reads the transcript and chat
  publish   writes features/*.json for the public site
  run       all of it, each Claude step capped per run (the nightly job). Receipts go first (owner, 2026-11-30), on
            what earlier runs indexed, so a usage limit hit later never starves them: themes -> receipts ->
            topics -> stories -> tags -> reddit -> chatvs -> publish -> older streams' topics with what is left

Every Claude answer goes through `claude -p` on the owner's subscription (reel.run_cli) and is cached under
archive/reel/<kind>/, so a usage limit only pauses the work; the next run carries on. Working state (story list,
review queue, Reddit counts) lives in archive/features/, which the public site never reads. Only features/ (the
`features` path) is public, and it holds no Reddit usernames, no chat usernames and no receipts the check or the owner rejected.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import reel
from common import P, get_logger, load_config, make_dirs

log = get_logger("features")
VERSION = 1
DEFAULTS = {
    "topic_model": "claude-sonnet-5-5", "topics_effort": "low", "part_s": 7200, "topics_max_requests": 80, "older_topics_max_requests": 40,
    # older streams (YouTube re-uploads): up to older_topics_max_requests in the topics step (inside topics_max_requests),
    # then up to this many more at the very end of the run, after everything else had its turn (2026-11-30)
    "older_topics_leftover_requests": 60,
    "stories_effort": "medium", "stories_batch": 250, "stories_max_requests": 20,
    # receipts_max_requests: 20 during the catch-up week (owner, 2026-11-30: cap it so the hourly fact-checks are never
    # starved of usage while the older streams and the first all-weeks pass go through); raise to 40 after ~Dec 7
    "receipts_effort": "high", "rverify_effort": "high", "receipts_max_requests": 20, "rverify_max_requests": 30,
    # themes (2026-11-30): stories grouped into recurring themes by the topic model; a theme's positions from every week
    # go to the receipt finder together, at most theme_max_positions per request (spread evenly over the whole period)
    "themes_effort": "medium", "themes_batch": 150, "themes_max_requests": 4, "theme_max_positions": 150,
    "receipt_min_positions": 4, "receipt_min_days": 7, "receipt_context_s": 120,
    # chatvs_max_requests 0: the Chat vs Hasan page was cut (owner, 2026-12-17: little used), so no Claude requests for it
    "chatvs_effort": "medium", "chatvs_max_requests": 0, "chatvs_min_pushback": 12, "chatvs_ratio": 2.5,
    "chatvs_deleted_min": 30, "chatvs_per_stream": 4,
    "reddit_dir": "", "reddit_top_posts": 8,
    "story_min_minutes": 8, "story_min_reddit": 30,
    "cli_workers": 2, "part_min_lines": 30,
    "tags_effort": "low", "tags_batch": 60, "tags_max_requests": 10,
    "orbit": [], "orbit_min_reddit": 20, "orbit_story_min_reddit": 8, "outsiders": [],
    # plain blindspots are measured against general-audience subreddits only (owner, 2026-11-25): partisan and fan subs
    # (r/Destiny, r/neoliberal, r/ukraine ...) would make "big story" mean "big in one camp"
    "broad_subs": ["news", "politics", "worldnews", "LivestreamFail"], "blindspot_min_broad": 100,
    "blindspot_min_broad_subs": 2,
    # the owner's limits on mentions, applied to mentions Claude confirmed are about the story (not raw keyword hits)
    "blindspot_max_said_on_days": 2, "blindspot_max_said": 6,
    "bspost_effort": "medium", "bscheck_effort": "medium", "bspost_batch": 150, "bscheck_batch": 20,
    "blindspot_max_requests": 40,
    # why each blindspot stands out against his own past coverage (owner, 2026-12-09): Opus writes it, Opus checks it
    "bswhy_effort": "high", "bswhyck_effort": "high", "bswhy_max_requests": 12, "bswhy_related": 10, "bswhy_mirror": 5,
    # owner, Nov 28: from the days with comment data on, comments in the matched threads are the main volume measure
    # (the same news is posted many times); see volume(). A story he covered substantively more than
    # `late_after_days` after its Reddit peak is "covered late", not a blindspot.
    "blindspot_min_comments": 1000, "blindspot_breadth_posts": 3, "blindspot_breadth_comments": 100,
    "late_after_days": 3, "late_min_minutes": 5, "late_min_mentions": 3,
}
KINDS = ["news_politics", "israel_palestine", "war_and_foreign_policy", "streamers_and_internet", "culture_and_entertainment",
         "games", "sports", "science_tech_health", "personal_or_stream", "other"]
# Communities, for the Spotlight coverage bars. Groupings are a reading aid; every subreddit is also shown by name.
GROUPS = {
    "Streamer communities": ["LivestreamFail", "Hasan_Piker", "Destiny", "Asmongold", "atrioc", "h3h3productions", "LeftoversH3"],
    "Left": ["dsa", "TankieTheDeprogram", "Palestine"],
    "Liberal & center": ["neoliberal", "thebulwark", "thedavidpakmanshow", "samharris"],
    "Right": ["Conservative"],
    "Debate & mixed": ["PoliticalCompassMemes", "IsraelPalestine", "DecodingTheGurus"],
    "News": ["news", "politics", "worldnews", "ukraine"],
    "Pop culture": ["Fauxmoi", "youtubedrama"],
}
GROUP_OF = {s.lower(): g for g, subs in GROUPS.items() for s in subs}
REDDIT_FILE = re.compile(r"^r_(?P<sub>[A-Za-z0-9_]+)_(?P<kind>posts|comments)_(?P<lo>\d{4}-\d{2}-\d{2})_to_(?P<hi>\d{4}-\d{2}-\d{2})\.zip$")


def settings(cfg: dict) -> dict:
    return {**reel.settings(cfg), **DEFAULTS, **(cfg.get("features") or {})}


def work_dir(cfg: dict) -> Path:
    p = P(cfg, "archive_db").parent / "features"
    p.mkdir(parents=True, exist_ok=True)
    return p


def out_dir(cfg: dict) -> Path:
    paths = cfg.get("paths", {})
    p = P(cfg, "features") if "features" in paths else Path(cfg["_root"]) / "features"
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def save_json(p: Path, value) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(p)


def day(upload_date: str) -> str:
    return f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"


def clean_quote(q: str) -> bool:
    """Lines fit to show on their own: not a slur or hate keyword, no links or @mentions, a sensible length."""
    import chatflags
    words = len(q.split())
    return 6 <= words <= 45 and not chatflags.HATE_LEXICON.search(q) and "http" not in q and "@" not in q


def ask(cfg, st: dict, kind: str, reqs: list, cap: int) -> tuple[int, str | None]:
    """Answer the uncached requests (at most `cap`), via claude -p. Returns (answered, 'limit' or None)."""
    need = [r for r in reqs if not reel.usable(reel.cache_get(cfg, kind, r[0]))][:max(0, cap)]
    if not need:
        return 0, None
    sub = {**st, "model": st["topic_model"] if kind in ("topics", "tags", "themes") else st["model"], "cli_workers": st["cli_workers"]}
    try:
        return reel.run_cli(cfg, sub, kind, need), None
    except reel.UsageLimit as e:
        log.warning("%s: Claude usage limit (%s); the rest waits for the next run", kind, e)
        return 0, "limit"


def answer(cfg, kind: str, key: str):
    got = reel.cache_get(cfg, kind, key)
    return got.get("result") if got and got.get("status") == "succeeded" else None


# ---------------------------------------------------------------- pass A: topics per stream part
TOPIC_RUBRIC = """You index machine transcripts of HasanAbi's (Hasan Piker's) Twitch streams for a public archive read by
people from every side and from many online communities (streamer fans, political subreddits, Destiny's community).
The index must be neutral, specific and accurate.

For the part of the stream you are given, list each story or subject he spent real time on (about 2 minutes or more).
- label: specific and recognisable, the way a headline or a Reddit thread would name it: "Zohran Mamdani's NYC mayoral
  win", "Government shutdown over ACA subsidies", "xQc and Hasan argue about gambling sponsors". Never generic ("US
  politics", "news", "chatting"). Name the event, person or controversy.
- kind: the closest category. Use personal_or_stream for his own life, the stream itself, food, chatting with chat.
- start, end: seconds, taken from the [123s ...] timestamps of the first and last lines about it.
- minutes: about how many minutes of this part went to it (he can come back to a story several times).
- people: the named people central to it (at most 5).
- positions: up to 4 things HE asserted as his own view on it (not what a video, article, tweet, guest or chat said,
  and not sarcasm or a bit). position = one neutral, self-contained sentence of what he claimed or argued. quote = his
  exact words, copied from ONE line labelled Hasan. Only include positions he plainly holds. Not positions:
  * his analysis of what someone else did or decided (explaining or praising a politician's decision is commentary on
    that decision, not his own policy view, unless he states it as his own);
  * running his channel: moderating chat, banning someone, telling chat not to post something, following Twitch rules
    or the law on stream. That is public-facing conduct, not a view.
- quotables: up to 2 lines of his that would stand on their own for a reader (clear, memorable, about the story; not
  a slur, not a private person's details). quote copied exactly from one line labelled Hasan.

Lines are labelled Hasan, Guest, Media (videos he plays) or Auto-captions (older streams, speaker unknown: never quote
these as his). Media lines are shortened. The transcript is machine-made and can mishear; do not build anything on a
garbled line. Copy quotes exactly."""

TOPIC_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["topics"],
    "properties": {"topics": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["label", "kind", "start", "end", "minutes", "people", "positions", "quotables"],
        "properties": {
            "label": {"type": "string"}, "kind": {"type": "string", "enum": KINDS},
            "start": {"type": "number"}, "end": {"type": "number"}, "minutes": {"type": "number"},
            "people": {"type": "array", "items": {"type": "string"}},
            "positions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                     "required": ["position", "quote"],
                                                     "properties": {"position": {"type": "string"}, "quote": {"type": "string"}}}},
            "quotables": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                     "required": ["quote"], "properties": {"quote": {"type": "string"}}}}}}}}}


def part_text(turns: list[dict]) -> str:
    out = []
    for t in turns:
        text = t["text"] if t["speaker"] != "Media" else (t["text"][:160] + ("…" if len(t["text"]) > 160 else ""))
        out.append(f"[{t['start']:.0f}s {reel.fmt(t['start'])}] {t['speaker']}: {text}")
    return "\n".join(out)


def stream_parts(con, vid: str, size: float, min_lines: int = 30) -> list[list[dict]]:
    turns = reel.turns_of(con, vid)
    parts: dict[int, list[dict]] = defaultdict(list)
    for t in turns:
        parts[int(t["start"] // size)].append(t)
    return [parts[k] for k in sorted(parts) if sum(1 for t in parts[k] if t["speaker"] in ("Hasan", "Auto-captions")) >= min_lines]


def topic_requests(st: dict, con) -> list[tuple]:
    """(key, system, user, schema, meta) for every part of every stream, newest stream first."""
    out = []
    for v in con.execute("SELECT id, title, upload_date FROM videos ORDER BY upload_date DESC, id"):
        for i, part in enumerate(stream_parts(con, v["id"], st["part_s"], st["part_min_lines"])):
            text = part_text(part)
            user = f"Stream: \"{v['title']}\" ({day(v['upload_date'])})\n\n{text}"
            key = reel.h("topics", VERSION, st["topic_model"], v["id"], i, text)
            out.append((key, TOPIC_RUBRIC, user, TOPIC_SCHEMA, {"video_id": v["id"], "date": day(v["upload_date"]),
                                                                  "part": i, "turns": part}))
    return out


def find_line(quote: str, turns: list[dict], speakers=("Hasan",)) -> dict | None:
    q = reel.norm(quote)
    if not q.strip():
        return None
    for t in turns:
        if t["speaker"] in speakers and reel.quoted(quote, reel.norm(t["text"])):
            return t
    return None


def topic_entries(cfg, st: dict, con) -> list[dict]:
    """Every answered part's topics, with quotes checked against the transcript (unmatched quotes are dropped)."""
    out = []
    for key, _, _, _, meta in topic_requests(st, con):
        got = answer(cfg, "topics", key)
        if not got:
            continue
        turns = meta["turns"]
        lo, hi = turns[0]["start"], turns[-1]["end"]
        for n, tp in enumerate(got.get("topics") or []):
            label = " ".join(str(tp.get("label") or "").split())[:120]
            if not label:
                continue
            positions, quotables = [], []
            for p in tp.get("positions") or []:
                line = find_line(p.get("quote", ""), turns)
                if line:
                    positions.append({"position": p.get("position", "")[:300], "quote": p["quote"].strip(), "t": line["start"]})
            for q in tp.get("quotables") or []:
                line = find_line(q.get("quote", ""), turns)
                if line and clean_quote(q["quote"]):
                    quotables.append({"quote": q["quote"].strip(), "t": line["start"]})
            start = min(max(float(tp.get("start") or lo), lo), hi)
            out.append({"id": f"{key}-{n}", "video_id": meta["video_id"], "date": meta["date"], "label": label,
                        "kind": tp.get("kind") if tp.get("kind") in KINDS else "other", "start": start,
                        "minutes": round(min(max(float(tp.get("minutes") or 0), 0), st["part_s"] / 60), 1),
                        "people": [str(x)[:60] for x in (tp.get("people") or [])][:5],
                        "positions": positions, "quotables": quotables})
    return out


# ---------------------------------------------------------------- pass B: stories
STORY_RUBRIC = """You keep the story list for a neutral public archive of HasanAbi's streams, which is compared with
what Reddit communities were discussing at the same time.

You get the current story list and a batch of new items: topic labels from his streams ("stream") and titles of top
Reddit posts ("reddit"), each with a date. Put every item in a story.
- A story is one specific news event, controversy, person in the news or ongoing issue that people would recognise,
  e.g. "Government shutdown (Oct-Nov 2026)", "Zohran Mamdani's mayoral campaign", "Kick streamer controversy".
  Use an existing story when the item is about the same thing; otherwise create a new one.
- Use story "none" for items that are not a story: chatting, his personal life, generic subjects, memes, one-off jokes,
  Reddit posts that are only a clip of a streamer with no wider subject, and anything too vague to place.
- New stories: key (n1, n2, ...), a neutral title (at most 70 characters, no judgement words), kind, a one-sentence
  neutral summary, and 2-6 keywords: names or phrases that a Reddit title or comment about this story would contain
  and that rarely appear otherwise ("Mamdani", "government shutdown"). Never a common word or a first name alone.
  Keywords are matched case-insensitively as whole words."""

STORY_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["assign", "new"],
    "properties": {
        "assign": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["item", "story"],
                                              "properties": {"item": {"type": "integer"}, "story": {"type": "string"}}}},
        "new": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                           "required": ["key", "title", "kind", "summary", "keywords"],
                                           "properties": {"key": {"type": "string"}, "title": {"type": "string"},
                                                          "kind": {"type": "string", "enum": KINDS},
                                                          "summary": {"type": "string"},
                                                          "keywords": {"type": "array", "items": {"type": "string"}}}}}}}


def label_key(source: str, text: str) -> str:
    return reel.h(source, " ".join(text.lower().split()))


def stories_state(cfg) -> dict:
    return load_json(work_dir(cfg) / "stories.json", {"stories": {}, "assigned": {}})


def story_items(entries: list[dict], reddit_titles: list[dict]) -> list[dict]:
    """Unique items to place, oldest first: stream topic labels and top Reddit titles."""
    seen, items = set(), []
    for e in sorted(entries, key=lambda e: e["date"]):
        k = label_key("stream", e["label"])
        if k not in seen:
            seen.add(k)
            items.append({"key": k, "source": "stream", "date": e["date"], "text": e["label"]})
    for r in sorted(reddit_titles, key=lambda r: r["date"]):
        k = label_key("reddit", r["title"])
        if k not in seen:
            seen.add(k)
            items.append({"key": k, "source": "reddit", "date": r["date"], "text": f"r/{r['sub']}: {r['title']}"})
    return sorted(items, key=lambda i: i["date"])


def story_request(st: dict, state: dict, batch: list[dict]) -> tuple:
    known = "\n".join(f"{sid} | {s['title']} | {', '.join(s['keywords'])}" for sid, s in state["stories"].items()) or "(none yet)"
    items = "\n".join(f"{i} | {it['date']} | {it['source']} | {it['text']}" for i, it in enumerate(batch))
    user = f"Current stories (id | title | keywords):\n{known}\n\nNew items (item | date | source | text):\n{items}"
    return (reel.h("stories", VERSION, st["model"], user), STORY_RUBRIC, user, STORY_SCHEMA)


def good_keywords(words) -> list[str]:
    out = []
    for w in words or []:
        w = " ".join(str(w).split())
        if len(w) >= 4 and not w.isdigit() and w.lower() not in {"trump", "biden", "israel", "gaza", "america", "democrats",
                                                                  "republicans", "twitch", "reddit", "news", "war"}:
            out.append(w[:60])
    return out[:6]


def run_stories(cfg, st: dict, entries: list[dict], reddit_titles: list[dict], cap: int) -> tuple[int, str | None]:
    """Places new items in batches; each batch sees the stories made by the ones before it (so one request at a time)."""
    state = stories_state(cfg)
    todo = [it for it in story_items(entries, reddit_titles) if it["key"] not in state["assigned"]]
    done, why = 0, None
    while todo and done < cap:
        batch = todo[:st["stories_batch"]]
        req = story_request(st, state, batch)
        n, why = ask(cfg, st, "stories", [req], 1)
        got = answer(cfg, "stories", req[0])
        if got is None:
            if why or not reel.usable(reel.cache_get(cfg, "stories", req[0])):
                break
            for it in batch:            # refused or failed twice: leave these items out rather than loop on them
                state["assigned"][it["key"]] = "none"
        else:
            new = {}
            for s in got.get("new") or []:
                kw = good_keywords(s.get("keywords"))
                title = " ".join(str(s.get("title") or "").split())[:90]
                if not title or not kw:
                    continue
                sid = reel.h("story", title.lower())[:10]
                state["stories"].setdefault(sid, {"title": title, "kind": s.get("kind") if s.get("kind") in KINDS else "other",
                                                  "summary": str(s.get("summary") or "")[:300], "keywords": kw})
                new[str(s.get("key"))] = sid
            placed = {}
            for a in got.get("assign") or []:
                i, sid = a.get("item"), str(a.get("story"))
                if isinstance(i, int) and 0 <= i < len(batch):
                    placed[i] = new.get(sid) or (sid if sid in state["stories"] else "none")
            for i, it in enumerate(batch):
                state["assigned"][it["key"]] = placed.get(i, "none")
        save_json(work_dir(cfg) / "stories.json", state)
        todo = todo[len(batch):]
        done += 1
        if why:
            break
    return done, why


# ---------------------------------------------------------------- blindspot tags: orbit, proximity, who did what
EVENT_TYPES = ["attacks_on_civilians", "war_or_invasion", "crackdown_on_protest_or_dissent", "censorship_or_press_freedom",
               "elections_and_democracy", "human_rights_abuses", "terrorism", "other"]
BLOCS = {"us_and_allies": "US & allies", "not_us_allied": "Not allied with the US"}
TAG_RUBRIC = """You tag stories for a neutral public archive that compares how much attention HasanAbi (Hasan Piker) gave
different stories. For each story give:
- world_event: true for real-world political, military or human-rights events; false for internet or streamer drama,
  culture, games, sports and his own life.
- event_type: the closest type (other if none fits).
- actor: the country, government or armed group mainly responsible for the act at the centre of the story; empty if none.
- actor_bloc: us_and_allies (the US, Israel, the UK, EU and NATO states, Ukraine, Taiwan, Japan, South Korea,
  Australia, and US-aligned states such as Saudi Arabia or the UAE), not_us_allied (any other country, government or
  armed group: Russia, China, Iran, North Korea, Venezuela, Cuba, Hamas, Hezbollah, the Houthis, the RSF, juntas and
  so on), or neither (no state or armed group is the actor).
- target: who was harmed or affected, in a few words.
Record only who did what. Do not judge the act or the story."""
TAG_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["tags"],
    "properties": {"tags": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["id", "world_event", "event_type", "actor", "actor_bloc", "target"],
        "properties": {"id": {"type": "integer"}, "world_event": {"type": "boolean"},
                       "event_type": {"type": "string", "enum": EVENT_TYPES}, "actor": {"type": "string"},
                       "actor_bloc": {"type": "string", "enum": [*BLOCS, "neither"]}, "target": {"type": "string"}}}}}}


def run_tags(cfg, st: dict, cap: int) -> tuple[int, str | None]:
    """Who did what, for each story without tags yet (Sonnet, low effort, many stories per request)."""
    state = stories_state(cfg)
    tags = state.setdefault("tags", {})
    todo = [sid for sid in state["stories"] if sid not in tags]
    done, why = 0, None
    while todo and done < cap and not why:
        batch = todo[:st["tags_batch"]]
        user = "Stories (id | title | summary):\n" + "\n".join(
            f"{i} | {state['stories'][sid]['title']} | {state['stories'][sid]['summary']}" for i, sid in enumerate(batch))
        req = (reel.h("tags", VERSION, st["topic_model"], TAG_RUBRIC, user), TAG_RUBRIC, user, TAG_SCHEMA)
        _, why = ask(cfg, st, "tags", [req], 1)
        got = answer(cfg, "tags", req[0])
        if got is None and not reel.usable(reel.cache_get(cfg, "tags", req[0])):
            break
        by_id = {t.get("id"): t for t in (got or {}).get("tags") or []}
        for i, sid in enumerate(batch):
            t = by_id.get(i) or {}
            tags[sid] = {"world_event": bool(t.get("world_event")),
                         "event_type": t.get("event_type") if t.get("event_type") in EVENT_TYPES else "other",
                         "actor": str(t.get("actor") or "")[:60],
                         "actor_bloc": t.get("actor_bloc") if t.get("actor_bloc") in BLOCS else "neither",
                         "target": str(t.get("target") or "")[:80]}
        save_json(work_dir(cfg) / "stories.json", state)
        todo = todo[len(batch):]
        done += 1
    return done, why


def orbit_list(st: dict) -> list[dict]:
    out = []
    for o in st.get("orbit") or []:
        if o.get("name") and o.get("group") in ("orbit", "proximity", "adversary"):
            out.append({"name": str(o["name"]), "group": o["group"], "tie": o.get("tie", ""),
                        "variants": [" ".join(str(v).split()) for v in o.get("variants") or [] if len(str(v).strip()) >= 3]})
    return out


def orbit_matcher(st: dict):
    by = {v.lower(): o for o in orbit_list(st) for v in o["variants"]}
    if not by:
        return None, by
    rx = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(k) for k in sorted(by, key=len, reverse=True)) + r")(?!\w)", re.I)
    return rx, by


def hasan_mentions(con, stories: dict) -> dict[str, list[tuple]]:
    """Every line of Hasan's that contains one of a story's keywords: (date, video_id, t, text). A blindspot must
    count these, so a story he did mention in passing is never shown as one he ignored."""
    rx, by_kw = keyword_matcher(stories)
    out: dict[str, list[tuple]] = defaultdict(list)
    if rx is None:
        return out
    for r in con.execute("SELECT t.video_id, t.start, t.text, v.upload_date FROM turns t JOIN videos v ON v.id = t.video_id "
                         "WHERE t.speaker = 'Hasan' ORDER BY v.upload_date, t.start"):
        for sid in matches(rx, by_kw, r[2]):
            out[sid].append((day(r[3]), r[0], r[1], r[2][:200]))
    return out


# ---------------------------------------------------------------- Reddit: counts per story, subreddit and day
def reddit_files(st: dict) -> list[tuple[Path, dict]]:
    """Posts and comments files from the Reddit pulls, with the days each one is used for. Overlapping pulls of the
    same subreddit and kind count once: each day goes to the largest file that covers it."""
    root = Path(st["reddit_dir"]).expanduser() if st["reddit_dir"] else None
    if not root or not root.is_dir():
        return []
    found = []
    for p in root.glob("*/*/r_*.zip"):
        if p.parts[-3] in ("histories", "repull") or p.parts[-3].startswith("bb_"):
            continue
        m = REDDIT_FILE.match(p.name)
        if m and m["sub"].lower() in GROUP_OF:
            found.append((p, m.groupdict()))
    found.sort(key=lambda x: -x[0].stat().st_size)
    owner: dict[tuple, Path] = {}
    out = []
    for p, m in found:
        d0, d1 = dt.date.fromisoformat(m["lo"]), dt.date.fromisoformat(m["hi"])
        days = []
        while d0 <= d1:
            k = (m["sub"].lower(), m["kind"], d0.isoformat())
            if k not in owner:
                owner[k] = p
                days.append(d0.isoformat())
            d0 += dt.timedelta(days=1)
        if days:
            out.append((p, {**m, "days": days}))
    return out


def iter_reddit(p: Path):
    with zipfile.ZipFile(p) as z:
        for name in z.namelist():
            with z.open(name) as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue


def keyword_matcher(stories: dict, only: set[str] | None = None):
    by_kw: dict[str, set[str]] = defaultdict(set)
    for sid, s in stories.items():
        if only is None or sid in only:
            for k in s["keywords"]:
                by_kw[k.lower()].add(sid)
    if not by_kw:
        return None, by_kw
    rx = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in sorted(by_kw, key=len, reverse=True)) + r")\b", re.I)
    return rx, by_kw


def matches(rx, by_kw, text: str) -> set[str]:
    if not text or rx is None:
        return set()
    return {sid for m in rx.finditer(text) for sid in by_kw.get(m.group(0).lower(), ())}


# ---------------------------------------------------------------- did it come up on stream at all (spelling-tolerant)
VOWELS = frozenset("aeiouy")


def skeleton(text: str) -> str:
    """Words as their consonants with doubled letters collapsed, between bars. Speech-to-text spells names many ways:
    'Ben-Gvir', 'Bengavir' and 'Ben-Givir' all become |bn|gvr| or |bngvr|, 'Alex Pretti' and 'alex pretty' |lx|prt|."""
    words = []
    for w in re.findall(r"[a-z]+", text.lower()):
        s = re.sub(r"(.)\1+", r"\1", "".join(c for c in w if c not in VOWELS))
        if s:
            words.append(s)
    return "|" + "|".join(words) + "|"


def fuzzy_pattern(keyword: str) -> str | None:
    """A pattern over skeleton() text that ignores word splits, or None when the keyword is matched exactly only:
    under 5 consonants ('Gaza', 'Trump'), or with digits or symbols ('9/11', 'Proposition 50', 'H-1B'), whose
    skeleton would drop the very part that makes it specific. It is only a fast first pass; loose_match decides."""
    if any(c.isdigit() or not (c.isalpha() or c in " -'.’") for c in keyword):
        return None
    k = skeleton(keyword).replace("|", "")
    if len(k) < 5:
        return None
    return r"\|" + r"\|?".join(re.escape(c) for c in k) + r"\|"


LOOSE_MIN_RATIO = 0.75


def loose_match(keyword: str, text: str) -> str | None:
    """The words of `text` that spell `keyword` loosely, or None. Same consonants in order, as whole words, and also:
    at most one word more than the keyword has, and close in full spelling. Without those two checks the skeleton
    alone joins short common words into a name: 'story should' was read as 'Starshield' (Nov 2026)."""
    if fuzzy_pattern(keyword) is None:
        return None
    target = skeleton(keyword).replace("|", "")
    want = re.sub(r"[^a-z]", "", keyword.lower())
    n_kw = len(re.findall(r"[a-z]+", keyword.lower()))
    words = re.findall(r"[a-z]+", text.lower())
    sk = [re.sub(r"(.)\1+", r"\1", "".join(c for c in w if c not in VOWELS)) for w in words]
    from difflib import SequenceMatcher
    for i in range(len(words)):
        if not sk[i] or not target.startswith(sk[i]):
            continue
        acc = ""
        for j in range(i, min(len(words), i + n_kw + 1)):
            acc += sk[j]
            if not target.startswith(acc):
                break
            if acc == target and sk[j]:
                span = words[i:j + 1]
                if SequenceMatcher(None, "".join(span), want).ratio() >= LOOSE_MIN_RATIO:
                    return " ".join(span)
                break
    return None


def aired_mentions(con, stories: dict, sids: set[str]) -> dict[str, list[tuple]]:
    """Every transcript line, by anyone (Hasan, a guest, a video he played, the auto-captions of the older streams),
    that mentions one of these stories' keywords, spelled exactly or loosely. A blindspot needs this to be near zero:
    'he never talked about it' must survive misspelled names and streams without speaker labels."""
    exact_rx, exact_by = keyword_matcher({sid: {"keywords": [k for k in stories[sid]["keywords"] if fuzzy_pattern(k) is None]}
                                          for sid in sids})
    fuzzy = [(re.compile(fuzzy_pattern(k)), sid, k) for sid in sids for k in dict.fromkeys(stories[sid]["keywords"])
             if fuzzy_pattern(k)]
    any_fuzzy = re.compile("|".join(f"(?:{r.pattern})" for r, _, _ in fuzzy)) if fuzzy else None
    out: dict[str, list[tuple]] = defaultdict(list)
    if not sids:
        return out
    for r in con.execute("SELECT t.video_id, t.start, t.text, t.speaker, v.upload_date FROM turns t "
                         "JOIN videos v ON v.id = t.video_id ORDER BY v.upload_date, t.start"):
        hit = matches(exact_rx, exact_by, r[2])
        if any_fuzzy is not None and r[2]:
            sk = skeleton(r[2])
            if any_fuzzy.search(sk):
                hit |= {sid for rx, sid, k in fuzzy if sid not in hit and rx.search(sk) and loose_match(k, r[2])}
        for sid in hit:
            # (date, video, t, speaker, text shown, full line: the mention check reads all of it)
            out[sid].append((day(r[4]), r[0], r[1], r[3], r[2][:200], r[2]))
    return out


def scan_reddit(cfg, st: dict, stories: dict) -> dict:
    """Per file (cached by size, date and keywords): totals per day, and per story the matching posts and comments per
    day plus its top posts. Only posts that were not removed are counted or shown."""
    cache_dir = work_dir(cfg) / "reddit"
    files = reddit_files(st)
    for p, m in files:
        stat = p.stat()
        ck = cache_dir / (reel.h(str(p), stat.st_size, int(stat.st_mtime), m["days"]) + ".json")
        c = load_json(ck, None) or {"sub": m["sub"], "kind": m["kind"], "totals": None, "stories": {}, "kw": {}}
        sig = {sid: reel.h(s["keywords"]) for sid, s in stories.items()}
        stale = {sid for sid in stories if c["kw"].get(sid) != sig[sid]}
        if c["totals"] is not None and not stale:
            continue
        rx, by_kw = keyword_matcher(stories, stale)
        totals: Counter = Counter()
        res = {sid: {"days": Counter(), "top": []} for sid in stale}
        days = set(m["days"])
        for d in iter_reddit(p):
            try:
                when = dt.datetime.fromtimestamp(int(float(d.get("created_utc") or 0)), dt.timezone.utc).date().isoformat()
            except (TypeError, ValueError, OverflowError):
                continue
            if when not in days:
                continue
            if m["kind"] == "posts":
                if d.get("removed_by_category") or d.get("over_18"):
                    continue
                text = f"{d.get('title') or ''}\n{(d.get('selftext') or '')[:3000]}"
            else:
                body = d.get("body") or ""
                if body in ("[removed]", "[deleted]"):
                    continue
                text = body[:3000]
            totals[when] += 1
            for sid in matches(rx, by_kw, text):
                res[sid]["days"][when] += 1
                if m["kind"] == "posts":
                    res[sid]["top"].append({"title": (d.get("title") or "")[:300], "score": int(d.get("score") or 0),
                                            "comments": int(d.get("num_comments") or 0), "date": when,
                                            "url": "https://www.reddit.com" + (d.get("permalink") or "")})
        c["totals"] = c["totals"] or dict(totals)
        for sid, r in res.items():
            top = sorted(r["top"], key=lambda x: -x["score"])[:5]
            c["stories"][sid] = {"days": dict(r["days"]), "top": top}
            c["kw"][sid] = sig[sid]
        save_json(ck, c)
    merged = {"totals": defaultdict(Counter),
              "stories": defaultdict(lambda: {"days": defaultdict(Counter), "post_days": defaultdict(Counter), "top": []})}
    for p, m in files:
        stat = p.stat()
        c = load_json(cache_dir / (reel.h(str(p), stat.st_size, int(stat.st_mtime), m["days"]) + ".json"), None)
        if not c:
            continue
        sub = m["sub"]
        for d, n in (c["totals"] or {}).items():
            merged["totals"][sub][d] += n
        for sid, r in c["stories"].items():
            if sid not in stories:
                continue
            for d, n in r["days"].items():
                merged["stories"][sid]["days"][sub][d] += n
                if m["kind"] == "posts":      # the blindspot yardstick counts posts only (calibrated on posts)
                    merged["stories"][sid]["post_days"][sub][d] += n
            merged["stories"][sid]["top"] += [{**x, "sub": sub} for x in r["top"]]
    return merged


def reddit_top_titles(st: dict) -> list[dict]:
    """The highest-scoring posts per subreddit and week: what each community was talking about, for the story list."""
    best: dict[tuple, list] = defaultdict(list)
    for p, m in reddit_files(st):
        if m["kind"] != "posts":
            continue
        days = set(m["days"])
        for d in iter_reddit(p):
            if d.get("removed_by_category") or d.get("over_18") or d.get("stickied"):
                continue
            try:
                when = dt.datetime.fromtimestamp(int(float(d.get("created_utc") or 0)), dt.timezone.utc).date()
            except (TypeError, ValueError, OverflowError):
                continue
            if when.isoformat() not in days:
                continue
            week = (when - dt.timedelta(days=when.weekday())).isoformat()
            best[(m["sub"], week)].append((int(d.get("score") or 0), d.get("title") or "", when.isoformat()))
    out = []
    for (sub, _), posts in best.items():
        for score, title, when in sorted(posts, reverse=True)[:st["reddit_top_posts"]]:
            if len(title.split()) >= 3:
                out.append({"sub": sub, "title": title[:200], "date": when, "score": score})
    return out


# ---------------------------------------------------------------- passes C and D: receipts
RECEIPT_RUBRIC = """You look for "receipts" for a neutral public archive of HasanAbi's (Hasan Piker's) streams: pairs of
moments, on different days, where his own stated positions on the same question genuinely conflict. People from his
own community and from communities critical of him both read these, so be strict and fair. A wrong receipt is far
worse than a missed one.

Count a pair only when
- both are his own view (not reading, quoting, a bit or sarcasm), on the SAME question, and
- a fair viewer would agree they cannot both be his position at once.
Not a receipt: a change that follows new facts or events (say what changed), nuance or a caveat added, different
subjects that only sound alike, conditional statements ("if X then Y"), tone changes, or holding two compatible views.
Also not a receipt:
- public-facing conduct set against a view. A streamer moderating his chat or keeping to platform rules (banning calls
  for violence, refusing to endorse something on stream) does not contradict what he thinks; he can hold a private
  view he cannot say on stream. Only compare things he SAID as his view with other things he said as his view.
- his analysis of someone else's decisions (a politician, a government) set against his own position. Describing,
  explaining or praising what another person did is commentary on them, not a stance of his own.

kind: reversal (he moved from one position to the other), contradiction (they clash without a clear direction), or
double_standard (the same act judged oppositely depending on who did it).
question: the shared question in neutral words. strength 1-5 (5 = plainly opposite). Return an empty list if none."""

RECEIPT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["pairs"],
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["a", "b", "kind", "question", "strength", "why"],
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"},
                       "kind": {"type": "string", "enum": ["reversal", "contradiction", "double_standard"]},
                       "question": {"type": "string"}, "strength": {"type": "integer"}, "why": {"type": "string"}}}}}}

RVERIFY_RUBRIC = """You double-check a possible "receipt" for a neutral public archive of HasanAbi's (Hasan Piker's)
streams: two moments, on different days, where his stated positions may conflict. You get the transcript around
each quote. Nobody reviews it after you: what you confirm is published as is, so when in doubt, reject.

Confirm only if, read in context, both are his own sincere view (not reading something out, quoting, steelmanning, a
joke or a bit), both answer the same question, and they genuinely conflict. Reject if either side is really him
running his channel (moderating chat, banning someone, keeping to Twitch rules or the law on stream) or his analysis
of what someone else decided; neither is a position of his own. Reject if the context shows he was
quoting, joking or answering a different question, or if the later view follows new facts he cites (then say so).
Machine transcripts mishear: reject if a key line looks garbled.

If confirmed, write it for readers who do not know him: title (neutral, at most 80 characters, no mockery, e.g.
"On whether to vote for Harris"), then_said and now_said (what he said each time, one or two plain sentences each),
and context: anything fair readers should know (what happened in between, caveats he gave). Never call it a lie."""

RVERIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["confirmed", "why", "title", "then_said", "now_said", "context", "confidence"],
    "properties": {"confirmed": {"type": "boolean"}, "why": {"type": "string"}, "title": {"type": "string"},
                   "then_said": {"type": "string"}, "now_said": {"type": "string"}, "context": {"type": "string"},
                   "confidence": {"type": "string", "enum": ["low", "medium", "high"]}}}


def story_of(state: dict, e: dict) -> str:
    return state["assigned"].get(label_key("stream", e["label"]), "none")


def positions_by_story(state: dict, entries: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        sid = story_of(state, e)
        if sid == "none":
            continue
        for p in e["positions"]:
            out[sid].append({**p, "video_id": e["video_id"], "date": e["date"],
                             "pid": reel.h(e["video_id"], round(p["t"]), p["quote"])[:12]})
    return out


STORY_MAX_POSITIONS = 80                     # a per-story request sees at most this many (spread evenly)


def spread(ps: list, n: int) -> list:
    """At most n of ps, evenly spread over the whole list (ps is in date order, so over the whole period)."""
    return ps if len(ps) <= n else [ps[int(i * len(ps) / n)] for i in range(n)]


def receipt_ready(st: dict, ps: list[dict]) -> bool:
    """Enough positions, on at least two days, at least receipt_min_days apart."""
    dates = sorted({p["date"] for p in ps})
    return len(ps) >= st["receipt_min_positions"] and len(dates) >= 2 and \
        (dt.date.fromisoformat(dates[-1]) - dt.date.fromisoformat(dates[0])).days >= st["receipt_min_days"]


def receipt_requests(st: dict, state: dict, entries: list[dict]) -> list[tuple]:
    """Per story: (key, system, user, schema, meta). Unchanged since before themes, so earlier answers stay cached."""
    out = []
    for sid, ps in positions_by_story(state, entries).items():
        ps = sorted({p["pid"]: p for p in ps}.values(), key=lambda p: (p["date"], p["t"]))
        if not receipt_ready(st, ps):
            continue
        ps = spread(ps, STORY_MAX_POSITIONS)
        s = state["stories"][sid]
        lines = "\n".join(f"{i} | {p['date']} | {p['position']} | \"{p['quote']}\"" for i, p in enumerate(ps))
        user = f"Story: {s['title']} ({s['summary']})\n\nHis stated positions (n | date | position | his words):\n{lines}"
        out.append((reel.h("receipts", VERSION, st["model"], RECEIPT_RUBRIC, user), RECEIPT_RUBRIC, user, RECEIPT_SCHEMA,
                    {"story": sid, "positions": [{**p, "story": sid} for p in ps]}))
    return out


# ---------------------------------------------------------------- themes: stories grouped across weeks
THEME_RUBRIC = """You group stories for a neutral public archive of HasanAbi's (Hasan Piker's) streams into recurring
themes, so that what he said about the same long-running question in different weeks can be compared.

You get the current theme list and a batch of stories (each one news event, controversy, campaign or person in the
news, with the dates he talked about it). Put every story in one theme.
- A theme is a long-running subject he keeps coming back to, where his positions in different stories could answer
  the same questions, e.g. "Abdul El-Sayed's Michigan Senate campaign", "Democratic Party leadership and its
  establishment", "Israel, Gaza and US support for Israel", "Zohran Mamdani as candidate and mayor", "Ethan Klein and
  the H3 feud", "Coverage of Hasan Piker in the media". Use an existing theme when the story fits; otherwise create one.
- Keep themes specific enough that the positions in them are about related questions. No catch-alls such as "US
  politics", "news", "elections" or "streamers".
- Use theme "none" for a story that stands alone: a one-off event with no wider question he returns to, games, his
  personal life.
- New themes: key (t1, t2, ...), a neutral title (at most 70 characters, no judgement words) and a one-sentence neutral
  summary of the questions it covers."""

THEME_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["assign", "new"],
    "properties": {
        "assign": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["item", "theme"],
                                              "properties": {"item": {"type": "integer"}, "theme": {"type": "string"}}}},
        "new": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                           "required": ["key", "title", "summary"],
                                           "properties": {"key": {"type": "string"}, "title": {"type": "string"},
                                                          "summary": {"type": "string"}}}}}}


def themes_path(cfg) -> Path:
    return work_dir(cfg) / "themes.json"


def themes_state(cfg) -> dict:
    """{"themes": {tid: {title, summary}}, "assigned": {story id: tid or "none"}}; each story is placed once."""
    return load_json(themes_path(cfg), {"themes": {}, "assigned": {}})


def theme_request(st: dict, ts: dict, batch: list[tuple[str, dict, str, str]]) -> tuple:
    known = "\n".join(f"{tid} | {t['title']} | {t['summary']}" for tid, t in ts["themes"].items()) or "(none yet)"
    items = "\n".join(f"{i} | {d0} to {d1} | {s['title']} | {s['summary']}" for i, (_, s, d0, d1) in enumerate(batch))
    user = f"Current themes (id | title | summary):\n{known}\n\nStories (item | dates | title | summary):\n{items}"
    return (reel.h("themes", VERSION, st["topic_model"], THEME_RUBRIC, user), THEME_RUBRIC, user, THEME_SCHEMA)


def run_themes(cfg, st: dict, entries: list[dict], cap: int) -> tuple[int, str | None]:
    """Places each story that has positions in a theme, in batches (each sees the themes made before it), as
    run_stories does for stories. Sonnet (topic_model); a few requests the first time, then one now and then."""
    state, ts = stories_state(cfg), themes_state(cfg)
    by_story = positions_by_story(state, entries)
    todo = sorted(((sid, state["stories"][sid], min(p["date"] for p in ps), max(p["date"] for p in ps))
                   for sid, ps in by_story.items() if sid in state["stories"] and sid not in ts["assigned"]),
                  key=lambda x: (x[2], x[0]))
    done, why = 0, None
    while todo and done < cap:
        batch = todo[:st["themes_batch"]]
        req = theme_request(st, ts, batch)
        _, why = ask(cfg, st, "themes", [req], 1)
        got = answer(cfg, "themes", req[0])
        if got is None:
            if why or not reel.usable(reel.cache_get(cfg, "themes", req[0])):
                break
            for sid, *_ in batch:            # refused or failed twice: no theme for these (per-story checks only)
                ts["assigned"][sid] = "none"
        else:
            new = {}
            for t in got.get("new") or []:
                title = " ".join(str(t.get("title") or "").split())[:90]
                if not title:
                    continue
                tid = reel.h("theme", title.lower())[:10]
                ts["themes"].setdefault(tid, {"title": title, "summary": str(t.get("summary") or "")[:300]})
                new[str(t.get("key"))] = tid
            placed = {}
            for a in got.get("assign") or []:
                i, tid = a.get("item"), str(a.get("theme"))
                if isinstance(i, int) and 0 <= i < len(batch):
                    placed[i] = new.get(tid) or (tid if tid in ts["themes"] else "none")
            for i, (sid, *_) in enumerate(batch):
                ts["assigned"][sid] = placed.get(i, "none")
        save_json(themes_path(cfg), ts)
        todo = todo[len(batch):]
        done += 1
        if why:
            break
    return done, why


def theme_members(state: dict, ts: dict, by_story: dict[str, list[dict]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for sid, tid in ts["assigned"].items():
        if tid != "none" and tid in ts["themes"] and sid in by_story and sid in state["stories"]:
            out[tid].append(sid)
    return out


def theme_receipt_requests(st: dict, state: dict, ts: dict, entries: list[dict]) -> list[tuple]:
    """Per theme: every position of every story in it, from every week. A theme is asked about when it adds something
    to the per-story requests: two or more stories, or one story with more positions than a per-story request shows.
    More than theme_max_positions: split into the fewest requests that fit, request k taking every n-th position from
    the k-th, so each one spans the whole period and every story, and together they show every position once."""
    by_story = positions_by_story(state, entries)
    out = []
    for tid, sids in sorted(theme_members(state, ts, by_story).items()):
        ps = {}
        for sid in sorted(sids):
            for p in by_story[sid]:
                ps.setdefault(p["pid"], {**p, "story": sid})
        ps = sorted(ps.values(), key=lambda p: (p["date"], p["t"], p["pid"]))
        if (len(sids) < 2 and len(ps) <= STORY_MAX_POSITIONS) or not receipt_ready(st, ps):
            continue
        n = -(-len(ps) // max(1, st["theme_max_positions"]))
        t = ts["themes"][tid]
        first = {sid: min(p["date"] for p in by_story[sid]) for sid in sids}
        names = {sid: f"S{i + 1}" for i, sid in enumerate(sorted(sids, key=lambda x: (first[x], x)))}
        legend = "\n".join(f"{names[sid]} = {state['stories'][sid]['title']}" for sid in names)
        for k in range(n):
            chunk = ps[k::n]
            if not receipt_ready(st, chunk):
                continue
            lines = "\n".join(f"{i} | {p['date']} | {names[p['story']]} | {p['position']} | \"{p['quote']}\""
                              for i, p in enumerate(chunk))
            part = f" (part {k + 1} of {n}, spread over the whole period)" if n > 1 else ""
            user = (f"Theme: {t['title']} ({t['summary']})\nIts stories:\n{legend}\n\n"
                    f"His stated positions{part} (n | date | story | position | his words):\n{lines}")
            out.append((reel.h("receipts", VERSION, st["model"], RECEIPT_RUBRIC, user), RECEIPT_RUBRIC, user,
                        RECEIPT_SCHEMA, {"theme": tid, "stories": sorted(sids), "chunks": n, "positions": chunk}))
    return out


def receipt_plan(st: dict, state: dict, ts: dict, entries: list[dict]) -> tuple[list[tuple], list[tuple]]:
    """(requests to ask, requests whose cached answers are read). Theme requests go first. A story whose whole theme
    fits in one theme request is not asked about on its own: that request holds all of its positions (an answer it
    already has is still read)."""
    themed = theme_receipt_requests(st, state, ts, entries)
    whole = {sid for r in themed if r[4]["chunks"] == 1 for sid in r[4]["stories"]}
    stories = receipt_requests(st, state, entries)
    return themed + [r for r in stories if r[4]["story"] not in whole], themed + stories


def context_text(con, vid: str, t: float, span: float) -> str:
    rows = [dict(r) for r in con.execute("SELECT start, end, speaker, text FROM turns WHERE video_id=? AND start BETWEEN ? AND ? "
                                         "ORDER BY start", (vid, t - span, t + span))]
    return part_text(rows)


def rverify_request(st: dict, con, story: dict, pa: dict, pb: dict, pair: dict) -> tuple:
    a_ctx = context_text(con, pa["video_id"], pa["t"], st["receipt_context_s"])
    b_ctx = context_text(con, pb["video_id"], pb["t"], st["receipt_context_s"])
    user = (f"Story: {story['title']}\nQuestion: {pair['question']}\nWhy it was suggested: {pair['why']}\n\n"
            f"FIRST, {pa['date']}: \"{pa['quote']}\"\n{a_ctx}\n\nSECOND, {pb['date']}: \"{pb['quote']}\"\n{b_ctx}")
    return (reel.h("rverify", VERSION, st["model"], RVERIFY_RUBRIC, user), RVERIFY_RUBRIC, user, RVERIFY_SCHEMA)


def queue_path(cfg) -> Path:
    return work_dir(cfg) / "receipts.json"


def run_receipts(cfg, st: dict, con, entries: list[dict]) -> str | None:
    state, ts = stories_state(cfg), themes_state(cfg)
    asked, reqs = receipt_plan(st, state, ts, entries)
    _, why = ask(cfg, st, "receipts", [r[:4] for r in asked], st["receipts_max_requests"])
    queue = load_json(queue_path(cfg), {})
    pending, seen = [], set()
    for r in reqs:
        got = answer(cfg, "receipts", r[0])
        if not got:
            continue
        ps, tid = r[4]["positions"], r[4].get("theme")
        for pair in got.get("pairs") or []:
            a, b = pair.get("a"), pair.get("b")
            if not (isinstance(a, int) and isinstance(b, int) and 0 <= a < len(ps) and 0 <= b < len(ps)) or a == b:
                continue
            if int(pair.get("strength") or 0) < 3:
                continue
            pa, pb = sorted((ps[a], ps[b]), key=lambda p: (p["date"], p["t"]))
            if pa["date"] == pb["date"]:
                continue
            rid = reel.h("receipt", pa["pid"], pb["pid"])[:12]
            if rid in queue or rid in seen:          # one check per pair, whether a story or a theme found it
                continue
            seen.add(rid)
            sid = pb["story"]                        # the later moment's story (a theme's pair can span two stories)
            about = {"title": ts["themes"][tid]["title"]} if tid else state["stories"][sid]
            pending.append((rid, sid, tid, pa, pb, pair, rverify_request(st, con, about, pa, pb, pair)))
    _, why2 = ask(cfg, st, "rverify", [p[6] for p in pending], st["rverify_max_requests"])
    for rid, sid, tid, pa, pb, pair, req in pending:
        got = answer(cfg, "rverify", req[0])
        if got is None:
            continue
        side = lambda p: {k: p[k] for k in ("video_id", "date", "t", "quote", "position")}
        queue[rid] = {"id": rid, "story": sid, "story_title": state["stories"][sid]["title"], "kind": pair["kind"],
                      "question": pair["question"], "strength": pair["strength"], "a": side(pa), "b": side(pb),
                      "confirmed": bool(got.get("confirmed")), "check": got.get("why", ""),
                      "title": got.get("title", "")[:100], "then_said": got.get("then_said", ""),
                      "now_said": got.get("now_said", ""), "context": got.get("context", ""),
                      "confidence": got.get("confidence", "low"),
                      # confirmed by pass D: published without waiting for the owner (decision of 2026-11-29)
                      "status": "approved" if got.get("confirmed") else "rejected_by_check",
                      "decided_by": "check",
                      "found": dt.date.today().isoformat()}
        if tid:                                      # working state only; the public file keeps its fields
            queue[rid].update(theme=tid, theme_title=ts["themes"][tid]["title"], a_story=pa["story"])
    save_json(queue_path(cfg), queue)
    return why or why2


def decide(cfg, rid: str, decision: str, note: str = "") -> dict:
    """The owner's override on a receipt: approved ones are published, rejected ones are taken down on this publish
    (and never come back on their own), pending hands it back to the check's verdict (published if it confirmed it)."""
    if decision not in ("approved", "rejected", "pending"):
        raise ValueError("decision must be approved, rejected or pending")
    queue = load_json(queue_path(cfg), {})
    if rid not in queue:
        raise KeyError(rid)
    queue[rid].update(status=decision, note=note[:500], decided=dt.datetime.now().isoformat(timespec="seconds"),
                      decided_by="owner")
    save_json(queue_path(cfg), queue)
    publish_receipts(cfg, queue)
    return queue[rid]


# ---------------------------------------------------------------- Chat vs Hasan
PUSHBACK = re.compile(
    r"\b(wrong|not true|that'?s false|false|no shot|bad take|l take|terrible take|cringe|disagree|hypocrit\w*|copium|"
    r"delusional|lying|liar|lies|fact ?check|source\?|clueless|yikes|bro what|hello\?+|what\?{2,}|huh\?+|"
    r"ratio|embarrassing|dishonest|misinfo\w*|cap)\b|\?{3,}", re.I)

# Identity-politics language in chat, and chat going after people outside the left
IDPOL = re.compile(      # words that frame things as identity politics; not war words like settlers or colonizers
    r"\b(woke|problematic|transphob\w*|homophob\w*|racis[tm]\w*|misogyn\w*|ableis[tm]\w*|sexis[tm]\w*|bigot\w*|"
    r"privilege[d]?|pronouns?|terfs?|islamophob\w*|anti-?black|whiteness|microaggression\w*|do better|"
    r"apologi[sz]e to|cishet|white feminis\w*)\b", re.I)
OUTSIDER_CHAT = re.compile(
    r"\b(libs?|liberals?|neolibs?|shitlibs?|centrists?|never ?trump\w*|republicans?|ex-?republicans?|grift\w*|sell-?outs?|"
    r"neocons?|warmongers?|war criminals?|fascists?|chuds?|rightoids?|bulwark|traitors?|ghouls?|sold out|platforming|"
    r"why (?:is|are) (?:he|you|they) (?:here|on)|dont trust|don't trust|cringe|gross|ew+)\b", re.I)
# Named people outside the left he might court (not "liberals" in general: when he attacks libs, chat agrees with him)
DEFAULT_OUTSIDERS = ["Bulwark", "Tim Miller", "Sarah Longwell", "JVL", "Jonathan V. Last", "Charlie Sykes", "Never Trump",
                     "Never Trumper", "Never Trumpers", "Liz Cheney", "Adam Kinzinger", "Pakman", "Ezra Klein", "Douthat",
                     "Mark Cuban", "Joe Rogan", "Theo Von", "Flagrant", "Andrew Schulz", "Tucker", "ex-Republican"]

CHATVS_RUBRIC = """You review moments from HasanAbi's (Hasan Piker's) Twitch streams for a neutral public archive's
"Chat vs Hasan" section: political moments where his own chat and he were not on the same page. You get the
transcript leading up to the moment and a sample of the chat during it (usernames removed).

Decide what happened. The archive mostly wants the first two:
- id_politics: chat is dug into identity politics (calling something or someone problematic, racist, transphobic,
  "do better", demands to apologise, purity tests) and Hasan wants nothing to do with it: he brushes it off, argues
  against it, or steers back to class or material politics.
- courting_outsider: Hasan is engaging or warming to someone outside the left that he sees as a possible ally (for
  example The Bulwark's Tim Miller or Sarah Longwell, ex-Republicans, Never Trumpers, centrists, liberal pundits or
  Democrats), while chat attacks that person or him for platforming them.
- pushback: a real share of chat disagreed with, doubted or mocked a political point HE made.
- split: chat was clearly divided about a political point he made.
- other: anything else. Video games (GTA and the like), entertainment, food, his life, hype, spam, donations, raids,
  mods sweeping spam, chat agreeing with him (including backing him when he bans or scolds a chatter), or chat
  reacting to a video rather than to him.
keep = true only for the first four, when a reader would find the moment worth a look.

If kept: title (neutral, at most 80 characters), who (for courting_outsider: the person or group he was engaging;
otherwise empty), hasan_said (what he said or argued, one or two plain sentences), chat_said (what chat said back,
one or two sentences, describing the mix fairly), quote (his key words, copied exactly from one line labelled
Hasan; empty if none fits), examples (up to 4 chat messages copied exactly from the sample, the clearest ones; never
slurs, threats or personal details), clip_start and clip_end (seconds, from line timestamps)."""

CHATVS_KINDS = ["id_politics", "courting_outsider", "pushback", "split", "other"]
CHATVS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["keep", "kind", "title", "who", "hasan_said", "chat_said", "quote", "examples", "clip_start", "clip_end"],
    "properties": {"keep": {"type": "boolean"}, "kind": {"type": "string", "enum": CHATVS_KINDS},
                   "title": {"type": "string"}, "who": {"type": "string"}, "hasan_said": {"type": "string"},
                   "chat_said": {"type": "string"}, "quote": {"type": "string"},
                   "examples": {"type": "array", "items": {"type": "string"}},
                   "clip_start": {"type": "number"}, "clip_end": {"type": "number"}}}


def outsider_rx(st: dict):
    names = [n for n in (st.get("outsiders") or DEFAULT_OUTSIDERS) if len(n.strip()) >= 3]
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?!\w)", re.I)


def off_topic_spans(entries: list[dict]) -> dict[str, list[tuple[float, float]]]:
    """Per stream, the stretches the topic index says were games or his own life (not politics)."""
    out: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for e in entries:
        if e["kind"] in ("games", "personal_or_stream", "sports", "culture_and_entertainment"):
            out[e["video_id"]].append((e["start"], e["start"] + max(e["minutes"], 1) * 60))
    return out


def chat_candidates(cfg, st: dict, con, entries: list[dict] | None = None) -> list[dict]:
    """Minutes worth a look, per stream, cached:
    - outsider: Hasan is talking about someone outside the left (st['outsiders']) and chat turns hostile;
    - idpol: identity-politics language in chat far above that stream's usual;
    - pushback: pushback words far above that stream's usual.
    Stretches the topic index marks as games or his personal life are skipped."""
    cache = load_json(work_dir(cfg) / "chatvs_minutes.json", {})
    orx = outsider_rx(st)
    skip = off_topic_spans(entries or [])
    out = []
    for v in con.execute("SELECT id, upload_date FROM videos ORDER BY upload_date DESC"):
        vid = v["id"]
        sig = "v4:" + str(con.execute("SELECT count(*) || ':' || coalesce(max(id), 0) FROM chat WHERE video_id=?", (vid,)).fetchone()[0])
        if cache.get(vid, {}).get("sig") != sig:
            mins: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])      # msgs, pushback, deleted, idpol, outsider
            for t, text, deleted, kind in con.execute("SELECT t, text, deleted, kind FROM chat WHERE video_id=?", (vid,)):
                if kind != "msg":
                    continue
                m = mins[int(t // 60)]
                m[0] += 1
                m[2] += 1 if deleted else 0
                if not deleted and text:
                    m[1] += 1 if PUSHBACK.search(text) else 0
                    m[3] += 1 if IDPOL.search(text) else 0
                    m[4] += 1 if OUTSIDER_CHAT.search(text) else 0
            cache[vid] = {"sig": sig, "minutes": {str(k): x for k, x in mins.items()}}
        mins = {int(k): x for k, x in cache[vid]["minutes"].items()}
        if not mins:
            continue
        talk = {int(r[0] // 60) for r in con.execute("SELECT start, text FROM turns WHERE video_id=? AND speaker='Hasan'", (vid,))
                if orx.search(r[1] or "")}
        near_talk = {k + d for k in talk for d in range(-1, 4)}
        busy = [x for x in mins.values() if x[0] >= 20]
        med = lambda i: (sorted(x[i] / x[0] for x in busy) or [0])[len(busy) // 2] if busy else 0
        base = {"push": med(1), "idpol": med(3), "out": med(4)}
        spans = skip.get(vid, [])
        found = []
        for k, (n, push, deleted, idp, outs) in mins.items():
            if n < 20 or any(a <= k * 60 <= b for a, b in spans):
                continue
            row = {"video_id": vid, "date": day(v["upload_date"]), "minute": k, "msgs": n, "pushback": push,
                   "share": round(push / n, 3), "base": round(base["push"], 3), "deleted": deleted,
                   "idpol": idp, "outsider": outs}
            hostile = (outs + push) / n
            if k in near_talk and outs + push >= 8 and hostile >= max(2 * (base["out"] + base["push"]), 0.08):
                found.append({**row, "why": "outsider", "tier": 0, "score": hostile / max(base["out"] + base["push"], 0.01)})
            elif idp >= 8 and idp / n >= max(st["chatvs_ratio"] * base["idpol"], 0.05):
                found.append({**row, "why": "idpol", "tier": 1, "score": (idp / n) / max(base["idpol"], 0.01)})
            elif push >= st["chatvs_min_pushback"] and push / n >= max(base["push"] * st["chatvs_ratio"], 0.06):
                found.append({**row, "why": "pushback", "tier": 2, "score": (push / n) / max(base["push"], 0.01)})
        found.sort(key=lambda c: (c["tier"], -c["score"]))
        picked = []
        for c in found:                      # one per 5 minutes; the strongest few per stream
            if all(abs(c["minute"] - p["minute"]) > 5 for p in picked):
                picked.append(c)
            if len(picked) >= st["chatvs_per_stream"]:
                break
        out += picked
    save_json(work_dir(cfg) / "chatvs_minutes.json", cache)
    return sorted(out, key=lambda c: (c["tier"], -c["score"]))   # outsider moments first, then identity politics, then pushback


def chatvs_request(st: dict, con, c: dict) -> tuple:
    lo, hi = c["minute"] * 60, c["minute"] * 60 + 60
    turns = [dict(r) for r in con.execute("SELECT start, end, speaker, text FROM turns WHERE video_id=? AND start BETWEEN ? AND ? "
                                          "ORDER BY start", (c["video_id"], lo - 240, hi + 30))]
    chat = [dict(r) for r in con.execute(
        "SELECT t, author, text FROM chat WHERE video_id=? AND t BETWEEN ? AND ? AND kind='msg' AND NOT deleted "
        "AND coalesce(text, '') != '' ORDER BY t, id", (c["video_id"], lo - 20, hi + 40))]
    if len(chat) > 250:
        chat = [chat[int(i * len(chat) / 250)] for i in range(250)]
    lines = "\n".join(f"[{m['t']:.0f}s] {m['text']}" for m in chat)
    user = (f"Stream date {c['date']}. Chat in this minute: {c['msgs']} messages, {c['pushback']} with pushback words "
            f"({c['share']:.0%} of messages; this stream's usual is {c['base']:.0%}), {c.get('idpol', 0)} with "
            f"identity-politics words, {c.get('outsider', 0)} attacking outsiders; {c['deleted']} deleted by mods. "
            f"Flagged because: {c['why']}.\n\n"
            f"TRANSCRIPT\n{part_text(turns)}\n\nCHAT SAMPLE\n{lines}")
    return (reel.h("chatvs", VERSION, st["model"], CHATVS_RUBRIC, user), CHATVS_RUBRIC, user, CHATVS_SCHEMA,
            {"chat": chat, "turns": turns})          # the rubric is in the key: a stricter rubric re-judges every moment


def chatvs_items(cfg, st: dict, con, cands: list[dict], run_claude: bool = True) -> tuple[list[dict], str | None]:
    reqs = [(c, chatvs_request(st, con, c)) for c in cands]
    why = None
    if run_claude:
        _, why = ask(cfg, st, "chatvs", [r[:4] for _, r in reqs], st["chatvs_max_requests"])
    import chatflags
    flagged = flagged_fps(cfg)
    out = []
    for c, r in reqs:
        got = answer(cfg, "chatvs", r[0])
        if not got or not got.get("keep") or got.get("kind") not in CHATVS_KINDS[:4]:
            continue
        by_text: dict[str, list[dict]] = defaultdict(list)
        for m in r[4]["chat"]:
            by_text[m["text"].strip()].append(m)
        examples = [e.strip() for e in got.get("examples") or [] if e.strip() in by_text and clean_example(e) and
                    not any(chatflags.fingerprint(c["video_id"], m["author"], m["text"]) in flagged for m in by_text[e.strip()])][:4]
        line = find_line(got.get("quote", ""), r[4]["turns"])
        lo = c["minute"] * 60
        start = float(got.get("clip_start") or lo - 60)
        start = min(max(start, lo - 300), lo + 60)
        out.append({"id": reel.h("chatvs", c["video_id"], c["minute"])[:10], "video_id": c["video_id"], "date": c["date"],
                    "kind": got["kind"], "title": got.get("title", "")[:100], "who": str(got.get("who") or "")[:80],
                    "hasan_said": got.get("hasan_said", ""),
                    "chat_said": got.get("chat_said", ""), "quote": got["quote"].strip() if line else "",
                    "quote_t": line["start"] if line else None, "examples": examples, "start": start, "minute": c["minute"],
                    "stats": {k: c.get(k, 0) for k in ("msgs", "pushback", "share", "base", "deleted", "idpol", "outsider")}})
    return out, why


def clean_example(text: str) -> bool:
    import chatflags
    return 2 <= len(text) <= 200 and not chatflags.HATE_LEXICON.search(text) and "http" not in text and "@" not in text


def flagged_fps(cfg) -> set[str]:
    """Fingerprints of chat lines the chat check flagged (sure or not): never shown as examples or in the quiz."""
    import chatflags
    p = chatflags.db_path(cfg)
    if not p.exists():
        return set()
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        rows = con.execute("SELECT fp FROM flags").fetchall()
        con.close()
    except sqlite3.Error:
        return set()
    return {r[0] for r in rows}


def single_run(cfg):
    """A process-long lock so the nightly timer and a hand-started run never overlap. None when another run holds it."""
    f = open(work_dir(cfg) / "run.lock", "w")
    try:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        return f
    except OSError:
        f.close()
        return None
    return f


# ---------------------------------------------------------------- blindspot check: is each hit really this story?
# Keywords catch other stories: "9/11" matches every 9/11 post and line, "Talarico" his Senate race. Before a plain
# blindspot goes up, Claude reads every broad-subreddit post the volume test counted and every transcript line that
# uses the keywords, and only the ones about this story count against the owner's thresholds.
BS_VERSION = 1
BS_RULES = """The archive's rules for blindspots (set by its owner):
- A blindspot is a big story he did not cover. Plain blindspots only count for political and world stories, never
  internet or streamer drama, culture, celebrities, sports or games.
- They are meant for things a streamer could have a vested interest in ignoring, so a false blindspot is far worse
  than a missed one: it says he ignored something he did cover.
- Any coverage counts, whatever he thought of it: commentary, analysis of what someone else did, a joke, reading a
  headline, a video he played, a guest talking about it. Running his channel (moderating chat, platform rules) is not
  a position, but talking about the story while doing it is still coverage."""

BS_POST_RUBRIC = f"""You check a possible "blindspot" for a neutral public archive of HasanAbi's (Hasan Piker's) streams:
a story the general-audience subreddits (r/news, r/politics, r/worldnews, r/LivestreamFail) talked about a lot on days
he streamed, while he barely touched it. The story was matched to Reddit posts by keywords, and keywords also catch
posts about other things (a story about one 9/11 controversy matches every post that says 9/11).

{BS_RULES}

You get the story and numbered post titles. Return:
- about: the numbers of the posts that are about THIS story: the same event or controversy, or a direct development of
  it. Not a post that only shares a name, place or keyword with it, and not a different event involving the same
  people or places. A post marked [thread] (a megathread, live or discussion thread) counts only if its title is
  specifically about this story; a general daily or omnibus thread does not.
- fit: true if the story is a real political or world news story, specific enough that a viewer could check whether
  he covered it; false for internet or streamer drama, culture, celebrity, sports, games, or a theme too vague to check.
- fit_reason: one short sentence."""
BS_POST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["about", "fit", "fit_reason"],
                  "properties": {"about": {"type": "array", "items": {"type": "integer"}}, "fit": {"type": "boolean"},
                                 "fit_reason": {"type": "string"}}}

BS_LINE_RUBRIC = f"""You check a possible "blindspot" for a neutral public archive of HasanAbi's (Hasan Piker's) streams
before it is published: a story he is said to have barely touched on stream. You get every transcript line from his
streams that uses the story's keywords (spelled exactly or loosely, since speech-to-text misspells names), each with
the lines around it. Lines come from Hasan, guests, videos he played (Media) or the auto-captions of older streams
(speaker unknown); all of them count as the story coming up on his stream.

{BS_RULES}

For each numbered hit, decide whether that moment discusses THIS story: the same event or controversy, or a direct
development of it, even briefly. A hit that only uses the same word, name or place for something else does not count:
another event involving the same person, a different story with the same keyword, another meaning of the word, a
misheard word. If you cannot tell but it plausibly refers to this story, answer true: a missed blindspot is better
than a false one. Return every hit number with about_story and a note of a few words on what the moment is about."""
BS_LINE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["hits"],
                  "properties": {"hits": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False, "required": ["id", "about_story", "note"],
                      "properties": {"id": {"type": "integer"}, "about_story": {"type": "boolean"},
                                     "note": {"type": "string"}}}}}}
MEGA = re.compile(r"mega ?thread|discussion thread|live thread|daily thread|open thread|weekly thread|\bthread\s*[:|-]", re.I)


def broad_posts(cfg, st: dict, stories: dict, sids: set[str]) -> dict[str, list[dict]]:
    """Every broad-subreddit post (not removed) that matches these stories' keywords: what the volume test counts,
    post by post, so the check can ask which are really about the story. Cached per file and story keywords."""
    broad = {b.lower() for b in st["broad_subs"]}
    cache_dir = work_dir(cfg) / "broad_posts"
    want = {sid: stories[sid] for sid in sids if sid in stories}
    out: dict[str, list[dict]] = defaultdict(list)
    if not want:
        return out
    sig = {sid: reel.h(s["keywords"]) for sid, s in want.items()}
    for p, m in reddit_files(st):
        if m["kind"] != "posts" or m["sub"].lower() not in broad:
            continue
        stat = p.stat()
        ck = cache_dir / (reel.h(str(p), stat.st_size, int(stat.st_mtime), m["days"], BS_VERSION) + ".json")
        c = load_json(ck, None) or {}
        stale = {sid for sid in want if (c.get(sid) or {}).get("sig") != sig[sid]}
        if stale:
            rx, by_kw = keyword_matcher(want, stale)
            found: dict[str, list] = {sid: [] for sid in stale}
            days = set(m["days"])
            try:
                for d in iter_reddit(p):
                    try:
                        ts = int(float(d.get("created_utc") or 0))
                        when = dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if when not in days or d.get("removed_by_category") or d.get("over_18"):
                        continue
                    title = (d.get("title") or "")[:300]
                    pid = str(d.get("id") or "") or (re.search(r"/comments/([a-z0-9]+)", d.get("permalink") or "") or [None, ""])[1]
                    for sid in matches(rx, by_kw, f"{d.get('title') or ''}\n{(d.get('selftext') or '')[:3000]}"):
                        found[sid].append({"id": pid, "date": when, "ts": ts, "sub": m["sub"], "title": title,
                                           "score": int(d.get("score") or 0), "comments": int(d.get("num_comments") or 0),
                                           "url": "https://www.reddit.com" + (d.get("permalink") or ""),
                                           "link": str(d.get("url") or "")[:500],
                                           "thread": bool(MEGA.search(title) or d.get("stickied") or d.get("distinguished"))})
            except (zipfile.BadZipFile, OSError) as e:
                log.warning("blindspot check: cannot read %s (%s); its posts are left out", p.name, e)
                continue
            for sid in stale:
                c[sid] = {"sig": sig[sid], "posts": found[sid]}
            save_json(ck, c)
        for sid in want:
            out[sid] += c[sid]["posts"]
    for sid, posts in out.items():
        seen, keep = set(), []
        for x in sorted(posts, key=lambda x: (x["date"], x["url"])):
            if x["url"] not in seen:
                seen.add(x["url"])
                keep.append(x)
        out[sid] = keep
    return out


COMMENT_LINK = re.compile(rb'"link_id"\s*:\s*"t3_([A-Za-z0-9]+)"')
COMMENT_TIME = re.compile(rb'"created_utc"\s*:\s*"?(\d+)')


def thread_comments(cfg, st: dict) -> tuple[dict[str, dict], set[str]]:
    """Comments per thread (post id) and day in the broad subreddits' comment files, and the days for which every
    broad subreddit has comment data. A story's engagement is the comments in ITS matched threads (by link_id), never
    keyword hits in comments. Cached per file."""
    broad = {b.lower() for b in st["broad_subs"]}
    cache_dir = work_dir(cfg) / "thread_comments"
    counts: dict[str, Counter] = defaultdict(Counter)
    covered: dict[str, set] = defaultdict(set)
    for p, m in reddit_files(st):
        if m["kind"] != "comments" or m["sub"].lower() not in broad:
            continue
        stat = p.stat()
        ck = cache_dir / (reel.h(str(p), stat.st_size, int(stat.st_mtime), m["days"], BS_VERSION) + ".json")
        c = load_json(ck, None)
        if c is None:
            days, per = set(m["days"]), defaultdict(Counter)
            try:
                with zipfile.ZipFile(p) as z:
                    for name in z.namelist():
                        with z.open(name) as f:
                            for line in f:
                                lk, tm = COMMENT_LINK.search(line), COMMENT_TIME.search(line)
                                if not lk or not tm:
                                    continue
                                when = dt.datetime.fromtimestamp(int(tm[1]), dt.timezone.utc).date().isoformat()
                                if when in days:
                                    per[lk[1].decode()][when] += 1
            except (zipfile.BadZipFile, OSError, ValueError, OverflowError) as e:
                log.warning("blindspot check: cannot read %s (%s); its comments are left out", p.name, e)
                continue
            c = {"days": m["days"], "counts": {k: dict(v) for k, v in per.items()}}
            save_json(ck, c)
        for pid, by_day in c["counts"].items():
            counts[pid].update(by_day)
        covered[m["sub"].lower()] |= set(c["days"])
    every = set.intersection(*(covered[b] for b in broad)) if all(covered.get(b) for b in broad) else set()
    return dict(counts), every


def canon_link(u: str) -> str:
    """A link without scheme, www/mobile/AMP variants, query or fragment: the same article posted twice matches."""
    u = (u or "").strip().lower().split("#")[0].split("?")[0]
    u = re.sub(r"^[a-z]+://", "", u)
    u = re.sub(r"^(www\d?|m|mobile|amp)\.", "", u)
    u = re.sub(r"(/amp|\.amp|/amp\.html)/?$", "", u).replace("/amp/", "/")
    return u.rstrip("/")


def distinct_posts(posts: list[dict]) -> list[list[dict]]:
    """Posts grouped into distinct items, per subreddit: the same canonical link, or near-identical titles (word
    overlap of 0.8 or more) within 48 hours. Self posts and Reddit-hosted media only merge by title."""
    groups: list[list[dict]] = []
    words = lambda t: set(re.findall(r"[a-z0-9]+", t.lower()))
    for x in sorted(posts, key=lambda x: (x["sub"], x.get("ts") or 0)):
        link = canon_link(x.get("link") or "")
        own = not link or "reddit.com" in link or "redd.it" in link
        tw = words(x["title"])
        for g in groups:
            if g[0]["sub"] != x["sub"]:
                continue
            for y in g:
                same_link = not own and canon_link(y.get("link") or "") == link
                yw = words(y["title"])
                near = (tw and yw and len(tw & yw) / len(tw | yw) >= 0.8
                        and abs((x.get("ts") or 0) - (y.get("ts") or 0)) <= 48 * 3600)
                if same_link or near:
                    g.append(x)
                    break
            else:
                continue
            break
        else:
            groups.append([x])
    return groups


def volume(st: dict, posts: list[dict], threads: dict, days: set[str], comment_days: set[str], keywords: list[str]) -> dict:
    """The volume test for a plain blindspot (owner, 2026-11-25; revised 2026-11-28 because the same news is posted
    many times, so comments say more than posts):
    - Posts are first collapsed to distinct items (distinct_posts). A megathread or discussion/live thread only counts
      when its title names the story (one of its keywords); generic daily or omnibus threads never count.
    - Days with comment data for all four broad subreddits (Nov 3 2026 on): the matched threads need 1,000+ comments
      on the compared days, and breadth: 2+ broad subreddits each with 3+ distinct posts or 100+ comments. The old
      post count does not apply to these days.
    - Days before that (posts only): 100+ distinct posts, from 2+ broad subreddits with 5+ distinct posts each.
    - A story spanning both periods qualifies if either period passes on its own compared days.
    Blindspots are ranked by comments, then distinct posts."""
    kw = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in keywords) + r")\b", re.I) if keywords else None
    use = [x for x in posts if not x.get("thread") or (kw is not None and kw.search(x["title"]))]
    p1, p2 = days - comment_days, days & comment_days
    out = {}
    early = [x for x in use if x["date"] in p1]
    g1 = distinct_posts(early)
    d1 = Counter(g[0]["sub"] for g in g1)
    out["posts_period"] = {"days": len(p1), "from": min(p1) if p1 else None, "to": max(p1) if p1 else None,
                           "raw": len(early), "distinct": len(g1), "distinct_by_sub": dict(d1.most_common()),
                           "pass": bool(p1) and len(g1) >= st["blindspot_min_broad"]
                           and sum(1 for n in d1.values() if n >= 5) >= st["blindspot_min_broad_subs"]}
    late = [x for x in use if x["date"] in p2]
    g2 = distinct_posts(late)
    d2 = Counter(g[0]["sub"] for g in g2)
    com = Counter()
    for x in late:
        com[x["sub"]] += sum(n for d, n in (threads.get(x.get("id") or "") or {}).items() if d in p2)
    subs = set(d2) | set(com)
    breadth = sum(1 for sb in subs if d2[sb] >= st["blindspot_breadth_posts"] or com[sb] >= st["blindspot_breadth_comments"])
    out["comments_period"] = {"days": len(p2), "from": min(p2) if p2 else None, "to": max(p2) if p2 else None,
                              "raw": len(late), "distinct": len(g2), "distinct_by_sub": dict(d2.most_common()),
                              "comments": sum(com.values()), "comments_by_sub": dict(com.most_common()),
                              "breadth": breadth,
                              "pass": bool(p2) and sum(com.values()) >= st["blindspot_min_comments"]
                              and breadth >= st["blindspot_min_broad_subs"]}
    out["threads_left_out"] = len(posts) - len(use)
    out["pass"] = out["posts_period"]["pass"] or out["comments_period"]["pass"]
    out["distinct"] = len(g1) + len(g2)
    out["raw"] = len(early) + len(late)
    out["comments"] = out["comments_period"]["comments"]
    out["by_sub"] = dict((d1 + d2).most_common())
    out["counted"] = [x for x in use if x["date"] in days]
    return out


def hit_context(con, vid: str, t: float) -> tuple[list, list]:
    rows = [dict(r) for r in con.execute("SELECT start, speaker, text FROM turns WHERE video_id=? AND start BETWEEN ? AND ? "
                                         "ORDER BY start", (vid, t - 60, t + 60))]
    return [r for r in rows if r["start"] < t][-3:], [r for r in rows if r["start"] > t][:3]


def hit_key(sid: str, s: dict, h: tuple) -> str:
    return reel.h("bsline", BS_VERSION, sid, s["title"], s["summary"], h[1], round(float(h[2]), 1), h[5])


def chat_mentions(cfg, con, s: dict, days: set[str]) -> dict:
    """How often his live chat used the story's keywords during his streams on these days: a count, and up to 3 example
    lines that pass the hate-word filter and that the chat check never flagged. No chatter names."""
    import chatflags
    vids = [r["id"] for r in con.execute("SELECT id, upload_date FROM videos") if day(r["upload_date"]) in days]
    rx, _ = keyword_matcher({"s": s})
    if not vids or rx is None:
        return {"n": 0, "examples": []}
    terms = {" ".join(re.findall(r"\w+", k)) for k in s["keywords"]} - {""}
    q = " OR ".join('"' + t + '"' for t in sorted(terms))
    marks = ",".join("?" * len(vids))
    try:
        rows = con.execute(f"SELECT c.video_id, c.author, c.text, c.deleted, c.kind FROM chat_fts f JOIN chat c ON c.id = f.rowid "
                           f"WHERE chat_fts MATCH ? AND c.video_id IN ({marks}) ORDER BY c.video_id, c.t",
                           (f"text : ({q})", *vids)).fetchall()
    except sqlite3.Error as e:
        log.warning("blindspot check: chat search failed (%s)", e)
        return {"n": 0, "examples": []}
    flagged = flagged_fps(cfg)
    n, examples = 0, []
    for r in rows:
        if r["kind"] != "msg" or r["deleted"] or not rx.search(r["text"] or ""):
            continue
        n += 1
        t = " ".join((r["text"] or "").split())
        if (len(examples) < 3 and len(t.split()) >= 4 and clean_example(t) and t not in examples
                and chatflags.fingerprint(r["video_id"], r["author"], r["text"]) not in flagged):
            examples.append(t)
    return {"n": n, "examples": examples}


def vol_numbers(v: dict) -> dict:
    return {k: v[k] for k in ("pass", "raw", "distinct", "comments", "by_sub", "threads_left_out", "posts_period",
                              "comments_period")}


def check_blindspots(cfg, st: dict, con, stories: dict, cands: dict[str, dict], aired: dict[str, list[tuple]],
                     run_claude: bool = True, posts_by: dict | None = None, threads=None,
                     waiting: set[str] = frozenset(), today: dt.date | None = None) -> dict[str, dict]:
    """For each plain-blindspot candidate (sid -> {"days": compared days, "mins": his minutes per day}): which matched
    broad posts and which transcript hits are really about the story, and the verdict under the owner's rules
    (volume() on the posts Claude confirmed; at most 2 confirmed mentions on the compared days and 6 overall).
    Status 'blindspot', 'late' (he covered it substantively, but more than 3 days after it peaked on Reddit),
    'rejected', or 'pending' (not all checked yet: no badge until it is). Answers are cached per post batch and per
    transcript hit, so a night with nothing new asks Claude nothing.
    A blindspot settles by the owner's 3-day rule (Nov 30, for the daily Reddit pull): only once the late window has
    passed (today is after the peak + late_after_days) and every stream day up to then is transcribed (`waiting`:
    untranscribed_days). Until then it stays 'pending' with the day it settles; 'rejected' and 'late' are decided as
    soon as the evidence decides them."""
    today = today or dt.date.today()
    ledger_p = work_dir(cfg) / "blindspot_lines.json"
    ledger = load_json(ledger_p, {})
    budget = st["blindspot_max_requests"] if run_claude else 0
    posts_by = posts_by if posts_by is not None else broad_posts(cfg, st, stories, set(cands))
    threads, comment_days = threads if threads is not None else thread_comments(cfg, st)
    results: dict[str, dict] = {}

    def spend(kind, reqs):
        nonlocal budget
        if budget <= 0 or not reqs:
            return
        n, why = ask(cfg, st, kind, reqs, budget)
        budget = 0 if why else budget - max(n, 1)

    for sid in sorted(cands, key=lambda sid: -len(posts_by.get(sid, []))):
        s, days, mins = stories[sid], set(cands[sid]["days"]), cands[sid].get("mins") or {}
        head = f"Story: {s['title']}\nSummary: {s['summary']}\nKeywords: {', '.join(s['keywords'])}\n"
        posts = [x for x in posts_by.get(sid, []) if x["date"] in days]
        raw = volume(st, posts, threads, days, comment_days, s["keywords"])
        res = {"status": "pending", "reason": "", "days": len(days), "from": min(days), "to": max(days),
               "comments_from": min(comment_days) if comment_days else None, "raw": vol_numbers(raw)}
        results[sid] = res
        # 1. the posts: which of the keyword matches are about this story
        chunks = [posts[i:i + st["bspost_batch"]] for i in range(0, len(posts), st["bspost_batch"])] or [[]]
        reqs = []
        for ch in chunks:
            user = head + "\nPosts (number | subreddit | date | title):\n" + "\n".join(
                f"{i} | r/{x['sub']} | {x['date']} | {'[thread] ' if x.get('thread') else ''}{x['title']}"
                for i, x in enumerate(ch))
            reqs.append((reel.h("bspost", BS_VERSION, st["model"], sid, user), BS_POST_RUBRIC, user, BS_POST_SCHEMA))
        spend("bspost", [r for r in reqs if not reel.usable(reel.cache_get(cfg, "bspost", r[0]))])
        got = [reel.cache_get(cfg, "bspost", r[0]) for r in reqs]
        if not all(reel.usable(g) for g in got):
            res["reason"] = "Reddit posts not checked yet"
            continue
        about, fit, fit_reason = [], True, ""
        for k, (ch, g) in enumerate(zip(chunks, got)):
            ans = g.get("result") if g.get("status") == "succeeded" else None
            if ans is None:          # refused or failed twice: none of this batch counts for the badge
                continue
            ids = {int(i) for i in ans.get("about") or [] if isinstance(i, int) and 0 <= i < len(ch)}
            about += [ch[i] for i in sorted(ids)]
            if k == 0:
                fit, fit_reason = bool(ans.get("fit")), str(ans.get("fit_reason") or "")[:200]
        v = volume(st, about, threads, days, comment_days, s["keywords"])
        counted = v.pop("counted")
        per_day = Counter(x["date"] for x in counted)
        com_day = Counter()
        for x in counted:
            for d, n in (threads.get(x.get("id") or "") or {}).items():
                if d in days and d in comment_days:
                    com_day[d] += n
        peak = max(per_day, key=lambda d: (per_day[d], d)) if per_day else None
        res["fit"], res["fit_reason"] = fit, fit_reason
        res["reddit"] = {**vol_numbers(v), "peak": peak, "per_day": dict(sorted(per_day.items())),
                         "comments_per_day": dict(sorted(com_day.items())),
                         "score": sum(x["score"] for x in counted), "top_score": max((x["score"] for x in counted), default=0),
                         "top": [{**{k: x[k] for k in ("title", "url", "sub", "date", "score")},
                                  "comments": sum((threads.get(x.get("id") or "") or {}).values()) or x["comments"]}
                                 for x in sorted(counted, key=lambda x: -x["score"]) if clean_example(x["title"][:200])][:8]}
        if not fit:
            res["status"], res["reason"] = "rejected", f"not a plain political or world story: {fit_reason}"
            continue
        if not v["pass"]:
            pp, cp = v["posts_period"], v["comments_period"]
            bits = []
            if pp["days"]:
                bits.append(f"before comment data: {pp['distinct']} distinct posts about it ({pp['raw']} posts) "
                            f"from {sum(1 for n in pp['distinct_by_sub'].values() if n >= 5)} subreddits with 5+ "
                            f"(needs {st['blindspot_min_broad']} from {st['blindspot_min_broad_subs']})")
            if cp["days"]:
                bits.append(f"with comment data: {cp['comments']:,} comments in its threads across {cp['distinct']} "
                            f"distinct posts, breadth {cp['breadth']} subreddits (needs {st['blindspot_min_comments']:,} "
                            f"and {st['blindspot_min_broad_subs']})")
            res["status"], res["reason"] = "rejected", "not enough Reddit volume about this story: " + "; ".join(bits)
            continue
        # 2. the transcript: every line that uses the keywords. Early ones (up to 3 days after the Reddit peak) decide
        # whether he covered it at the time and are checked first; later ones show whether he covered it late.
        late_from = (dt.date.fromisoformat(peak) + dt.timedelta(days=st["late_after_days"])).isoformat()
        is_late = lambda d: d > late_from
        hits = sorted(aired.get(sid, []), key=lambda h: (is_late(h[0]), h[0] not in days, h[0], h[2]))
        keys = [hit_key(sid, s, h) for h in hits]
        lim_on, lim_all = st["blindspot_max_said_on_days"], st["blindspot_max_said"]
        while True:
            verdicts = [ledger.get(k) for k in keys]
            found = [(h, x) for h, x in zip(hits, verdicts) if x and x["about"]]
            early = [h for h, _ in found if not is_late(h[0])]
            early_on = sum(1 for h in early if h[0] in days)
            todo = [i for i, x in enumerate(verdicts) if x is None]
            if early_on > lim_on or len(early) > lim_all or not todo or budget <= 0:
                break
            reqs, batches = [], []
            for b in range(max(1, st["cli_workers"])):
                idx = todo[b * st["bscheck_batch"]:(b + 1) * st["bscheck_batch"]]
                if not idx:
                    break
                parts = []
                for n, i in enumerate(idx):
                    h = hits[i]
                    before, after = hit_context(con, h[1], h[2])
                    ctx = lambda rows: " / ".join(f"{r['speaker']}: {r['text'][:300]}" for r in rows) or "(none)"
                    parts.append(f"#{n} | {h[0]} | {reel.fmt(h[2])} | {h[3]}\n  before: {ctx(before)}\n"
                                 f"  >> {h[3]}: {h[5][:1500]}\n  after: {ctx(after)}")
                user = head + "\nHits:\n" + "\n\n".join(parts)
                reqs.append((reel.h("bscheck", BS_VERSION, st["model"], sid, user), BS_LINE_RUBRIC, user, BS_LINE_SCHEMA))
                batches.append(idx)
            spend("bscheck", [r for r in reqs if not reel.usable(reel.cache_get(cfg, "bscheck", r[0]))])
            progress = False
            for r, idx in zip(reqs, batches):
                g = reel.cache_get(cfg, "bscheck", r[0])
                if not reel.usable(g):
                    continue
                ans = {x.get("id"): x for x in ((g.get("result") or {}).get("hits") or [])} if g.get("status") == "succeeded" else {}
                for n, i in enumerate(idx):
                    a = ans.get(n)
                    # no answer for a hit (refused, failed twice, left out): counted as a mention, never as silence
                    ledger[keys[i]] = ({"about": bool(a.get("about_story")), "note": str(a.get("note") or "")[:120]} if a
                                       else {"about": True, "note": "not checked: counted as a mention"})
                    progress = True
            save_json(ledger_p, ledger)
            if not progress:
                break
        on = sum(1 for h, _ in found if h[0] in days)
        late_hits = [h for h, _ in found if is_late(h[0])]
        late_min = {d: m for d, m in mins.items() if is_late(d) and m > 0}
        res["lines"] = {"total": len(hits), "checked": sum(1 for k in keys if k in ledger),
                        "on_days": sum(1 for h in hits if h[0] in days), "mentions_on_days": on,
                        "mentions": [{"date": h[0], "video_id": h[1], "t": h[2], "speaker": h[3], "text": h[4],
                                      "note": x["note"], "on_compared_days": h[0] in days, "late": is_late(h[0])}
                                     for h, x in found]}
        res["late"] = {"after": late_from, "mentions": len(late_hits), "minutes": round(sum(late_min.values()), 1)}
        if early_on > lim_on or len(early) > lim_all:
            res["status"] = "rejected"
            res["reason"] = (f"it came up on stream: {len(early)} transcript line{'s' if len(early) != 1 else ''} about "
                             f"this story by {late_from} ({early_on} on the compared days; limits {lim_on} and {lim_all})")
        elif todo:
            res["reason"] = f"{len(todo)} of {len(hits)} transcript lines not checked yet"
        elif res["late"]["minutes"] >= st["late_min_minutes"] or len(late_hits) >= st["late_min_mentions"]:
            first = min([h[0] for h in late_hits] + list(late_min))
            res["status"], res["late"]["first"] = "late", first
            res["late"]["days_after_peak"] = (dt.date.fromisoformat(first) - dt.date.fromisoformat(peak)).days
            res["reason"] = f"covered late: {res['late']['days_after_peak']} days after it peaked on Reddit"
        elif on > lim_on or len(found) > lim_all:
            res["status"] = "rejected"
            res["reason"] = (f"it came up on stream: {len(found)} transcript lines about this story ({on} on the "
                             f"compared days; limits {lim_on} and {lim_all})")
        else:
            settle = (dt.date.fromisoformat(late_from) + dt.timedelta(days=1)).isoformat()
            gaps = sorted(d for d in waiting if min(days) <= d <= late_from)
            res["settles"] = settle
            if today.isoformat() < settle or gaps:
                bits = [f"settles on {settle} ({st['late_after_days']} days after its Reddit peak on {peak})"]
                if gaps:
                    bits.append(f"waiting for the transcript of the stream on {', '.join(gaps)}")
                res["reason"] = "; ".join(bits)
            else:
                res["status"] = "blindspot"
        if res["status"] in ("blindspot", "late"):      # on the days the posts about it appeared: what the card names
            res["chat"] = chat_mentions(cfg, con, s, set(per_day) or days)
    return results


# ---------------------------------------------------------------- why a blindspot stands out (owner, 2026-12-09)
# A blindspot card explains why he would have been expected to cover the story, from his own past coverage of the same
# subject, and whether the story was bad press for his side or good press for people he criticises. The track record
# (related stories he covered, with minutes and his own quotes) is taken from the archive's data; Claude only writes
# the explanation from it, and a second Claude check confirms every claim against that evidence before it is shown.
WHY_VERSION = 3
WHY_SIDE = """His side, as the archive's owner defines it:
- his orbit and the politicians and groups he is close to (listed below when there are any);
- the left broadly: progressives, socialists, DSA and similar groups and politicians;
- in world stories, the governments and armed groups not allied with the US (Russia, China, Iran, Venezuela, Cuba,
  Hamas, Hezbollah and so on), which he is often accused of going easy on.
People he criticises are whoever his own quotes in the evidence show him criticising (for example establishment
Democrats such as Gavin Newsom). Do not assume he criticises someone unless a quote or story in the evidence shows it."""
WHY_RUBRIC = f"""You write one short note for a neutral public archive of HasanAbi's (Hasan Piker's) streams. The archive
has confirmed a "blindspot": a big political or world story that the general-audience subreddits talked about a lot
on days he streamed, while he did not cover it. The note says why a viewer would have expected him to cover it, using
only his own past coverage given as numbered evidence.

{BS_RULES}

{WHY_SIDE}

Evidence items are stories he did cover (minutes on stream, dates, and his own quoted views), marked [related] (same
subject or the same people) or [mirror] (the same kind of event with the other side of the US-allied / not US-allied
divide as the actor). Return:
- stake: bad_for_his_side if the story reflects badly on his side; good_for_critics_targets if it reflects well on
  someone the evidence shows him criticising; none if neither, or if the evidence does not show it.
- side: who, in a few plain words (e.g. "establishment Democrats such as Gavin Newsom"); empty when stake is none.
- text: two or three plain sentences. Say what he covered on this subject (with the minutes and dates as given) and
  how this story compares. Facts from the evidence only. Never claim to know his motive and never say he hid,
  buried or ignored it on purpose; say what he covered and what he did not, and let the reader judge. No judgement
  words (hypocrite, conveniently, suspiciously). Not hypocrisy: running his channel (moderating chat, platform
  rules); not his own view: his analysis of what someone else decided. If there is no relevant evidence, say only
  that the archive has no earlier coverage of this subject to compare it with.
  The status line says whether he never covered the story while it was in the news (blindspot) or covered it only
  later (covered late): for a late one say he covered it only later, never that he did not cover it. Write dates
  like "Nov 5, 2026" and times over 90 minutes in hours ("13.2 hours").
- cites: the evidence numbers the text relies on."""
WHY_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["stake", "side", "text", "cites"],
              "properties": {"stake": {"type": "string", "enum": ["bad_for_his_side", "good_for_critics_targets", "none"]},
                             "side": {"type": "string"}, "text": {"type": "string"},
                             "cites": {"type": "array", "items": {"type": "integer"}}}}
WHYCK_RUBRIC = f"""You check a short note before a neutral public archive of HasanAbi's (Hasan Piker's) streams publishes
it under a confirmed blindspot (a big story he did not cover). You get the story, the numbered evidence the note was
written from (stories he did cover, with minutes, dates and his own quotes) and the note.

{BS_RULES}

{WHY_SIDE}

Approve it (ok true) only if every fact in it (minutes, dates, what he said, who he criticised) is in the evidence, the
stake follows from the evidence (bad press for his side, or good press for someone a quote shows him criticising), and
it never claims to know his motive or uses judgement words. If it is fixable, give the corrected note in text (and the
corrected stake and side); if the stake itself is not supported, return stake none, side empty, and a text that only
says what he covered on this subject. problems: a few words on what was wrong, or empty."""
WHYCK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ok", "problems", "stake", "side", "text"],
                "properties": {"ok": {"type": "boolean"}, "problems": {"type": "string"},
                               "stake": {"type": "string", "enum": ["bad_for_his_side", "good_for_critics_targets", "none"]},
                               "side": {"type": "string"}, "text": {"type": "string"}}}
OTHER_BLOC = {"us_and_allies": "not_us_allied", "not_us_allied": "us_and_allies"}


# names too common to tie two stories together (nearly every political story mentions them)
WHY_STOP = {"trump", "donald", "president", "biden", "house", "senate", "congress", "democrats", "democratic",
            "republican", "republicans", "gop", "state", "states", "united", "american", "america", "white", "supreme",
            "court", "election", "news", "the"}
# "the same kind of event with the other side acting" only means something where someone acts on someone else
WHY_MIRROR_TYPES = {"attacks_on_civilians", "war_or_invasion", "crackdown_on_protest_or_dissent",
                    "censorship_or_press_freedom", "human_rights_abuses", "terrorism"}


def why_names(keywords: list[str]) -> set[str]:
    """The names in a story's keywords (capitalised words of 4+ letters, e.g. Newsom, Paraguay, Peña), lower-cased."""
    return {w.lower() for k in keywords for w in re.findall(r"\b[A-Z][\w'-]{3,}", k) if w.lower() not in WHY_STOP}


def track_record(st: dict, sid: str, by_id: dict, details: dict, theme_of: dict) -> list[dict]:
    """Stories he did cover (3+ minutes) that bear on this one: the same theme, or a name from its keywords in the
    other story's title or keywords ([related]); and the same kind of event with the other bloc as the actor
    ([mirror]). Most minutes first; each with up to 2 of his own stated views, those naming the shared name first.
    Data only: nothing here is written by Claude."""
    me = by_id[sid]
    names = why_names(details[sid].get("keywords", []))
    tid = theme_of.get(sid)
    tag = me.get("tags") or {}
    rel, mir = [], []
    for oid, o in by_id.items():
        if oid == sid or o["hasan_minutes"] < 3:
            continue
        words = set(re.findall(r"[\w'-]+", " ".join([o["title"], *details.get(oid, {}).get("keywords", [])]).lower()))
        shared = names & words
        if (tid and tid != "none" and theme_of.get(oid) == tid) or shared:
            rel.append((o, shared))
            continue
        ot = o.get("tags") or {}
        if (tag.get("world_event") and ot.get("world_event") and tag.get("event_type") in WHY_MIRROR_TYPES
                and ot.get("event_type") == tag.get("event_type") and OTHER_BLOC.get(tag.get("actor_bloc")) == ot.get("actor_bloc")):
            mir.append((o, set()))

    def item(o, shared, kind):
        ps = details.get(o["id"], {}).get("all_positions") or []
        named = lambda p: any(n in f"{p.get('position', '')} {p.get('quote', '')}".lower() for n in shared)
        pos = sorted(ps, key=lambda p: (named(p), p.get("date") or "", p.get("t") or 0))[-2:]
        return {"kind": kind, "id": o["id"], "title": o["title"], "minutes": o["hasan_minutes"], "first": o["first"],
                "last": o["last"], "shared": sorted(shared),
                "said": [{k: p.get(k) for k in ("position", "quote", "date", "video_id", "t")} for p in pos]}
    top = lambda xs, n: sorted(xs, key=lambda x: (-len(x[1]), -x[0]["hasan_minutes"]))[:n]
    return ([item(o, sh, "related") for o, sh in top(rel, st["bswhy_related"])] +
            [item(o, sh, "mirror") for o, sh in top(mir, st["bswhy_mirror"])])


def why_status(ev: dict | None) -> str:
    """The card's verdict in one line, so the note never says 'not covered' about a story he covered late."""
    ev = ev or {}
    if ev.get("status") == "late" and (ev.get("late") or {}).get("days_after_peak") is not None:
        return (f"Status: covered late. He did not cover it while it peaked on Reddit ({ev.get('peak')}); he covered it "
                f"{ev['late']['days_after_peak']} days after the peak, from {ev['late'].get('first')}.")
    return f"Status: blindspot. He did not cover it while it was in the news (Reddit peak {ev.get('peak')})."


def why_requests(st: dict, story: dict, tag: dict | None, record: list[dict], orbit: list[dict],
                 status: str = "") -> tuple[str, tuple]:
    ev = "\n".join(f"#{i} [{r['kind']}] {r['title']} | {r['minutes']} min | {r['first']} to {r['last']}" +
                   (f" | shares the name: {', '.join(r['shared'])}" if r.get("shared") else "") +
                   "".join(f"\n    {p['date']}: {p['position']} (his words: \"{(p['quote'] or '')[:300]}\")" for p in r["said"])
                   for i, r in enumerate(record)) or "(no earlier coverage in the archive)"
    who = "; ".join(f"{o['name']} ({o['group']})" for o in orbit if o["group"] in ("orbit", "proximity")) or "(none listed)"
    tg = f"\nWho did what: {tag.get('actor') or 'no state actor'} ({tag.get('actor_bloc')}), {tag.get('event_type')}" if tag else ""
    user = (f"Blindspot story: {story['title']}\nSummary: {story['summary']}{tg}\n{status}\n\nHis orbit and proximity list: {who}\n\n"
            f"Evidence (stories he did cover):\n{ev}")
    return user, (reel.h("bswhy", WHY_VERSION, st["model"], WHY_RUBRIC, user), WHY_RUBRIC, user, WHY_SCHEMA)


def blindspot_why(cfg, st: dict, sids: list[str], by_id: dict, details: dict, run_claude: bool = True) -> dict[str, dict]:
    """For each blindspot or covered-late story: its track record, and the checked note. A note that the check rejects
    and cannot fix, or that is not checked yet, is left out: the card then shows the track record only."""
    theme_of = themes_state(cfg)["assigned"]
    orbit = orbit_list(st)
    budget = st["bswhy_max_requests"] if run_claude else 0
    out = {}
    for sid in sids:
        record = track_record(st, sid, by_id, details, theme_of)
        user, req = why_requests(st, details[sid], by_id[sid].get("tags"), record, orbit,
                                 why_status(by_id[sid].get("evidence")))
        res = {"record": record, "stake": None, "side": "", "text": "", "cites": []}
        out[sid] = res
        if budget > 0 and not reel.usable(reel.cache_get(cfg, "bswhy", req[0])):
            n, lim = ask(cfg, st, "bswhy", [req], 1)
            budget = 0 if lim else budget - max(n, 1)
        draft = answer(cfg, "bswhy", req[0])
        if not draft or not str(draft.get("text") or "").strip():
            continue
        cites = sorted({c for c in draft.get("cites") or [] if isinstance(c, int) and 0 <= c < len(record)})
        cu = (f"{user}\n\nNote to check:\nstake: {draft.get('stake')}\nside: {draft.get('side')}\n"
              f"text: {draft.get('text')}\ncites: {cites}")
        ck = (reel.h("bswhyck", WHY_VERSION, st["model"], WHYCK_RUBRIC, cu), WHYCK_RUBRIC, cu, WHYCK_SCHEMA)
        if budget > 0 and not reel.usable(reel.cache_get(cfg, "bswhyck", ck[0])):
            n, lim = ask(cfg, st, "bswhyck", [ck], 1)
            budget = 0 if lim else budget - max(n, 1)
        got = answer(cfg, "bswhyck", ck[0])
        if not got:
            continue
        text = str(got.get("text") or "").strip() if not got.get("ok") else str(draft.get("text") or "").strip()
        stake = (got.get("stake") if not got.get("ok") else draft.get("stake")) or "none"
        side = str((got.get("side") if not got.get("ok") else draft.get("side")) or "").strip()
        if not text:
            continue
        res.update({"stake": stake if stake in ("bad_for_his_side", "good_for_critics_targets") else "none",
                    "side": side[:120] if stake != "none" else "", "text": text[:900], "cites": cites,
                    "checked": "approved" if got.get("ok") else "corrected"})
    return out


# ---------------------------------------------------------------- publish
def is_published(r: dict) -> bool:
    """Approved (by the second check, or by the owner), or still 'pending' from before 2026-11-29 / after a reset
    and confirmed by the check. Rejected by the owner or by the check: never."""
    return r.get("status") == "approved" or (r.get("status") == "pending" and bool(r.get("confirmed")))


def publish_receipts(cfg, queue: dict | None = None) -> int:
    queue = queue if queue is not None else load_json(queue_path(cfg), {})
    items = [{k: r[k] for k in ("id", "story", "story_title", "kind", "question", "a", "b", "title", "then_said",
                                "now_said", "context")} for r in queue.values() if is_published(r)]
    items.sort(key=lambda r: r["b"]["date"], reverse=True)
    save_json(out_dir(cfg) / "receipts.json", {"generated": dt.datetime.now().isoformat(timespec="seconds"), "receipts": items})
    return len(items)


def untranscribed_days(cfg, con, today: dt.date | None = None) -> set[str]:
    """Days with a stream that has no transcript yet: listed in logs/inventory.tsv (live, just ended, waiting for its
    download) or downloaded into data/audio, but not transcribed. A Twitch VOD whose YouTube copy is transcribed counts
    as transcribed. Such a day is not a compared day at all (stream_days leaves it out) and a blindspot that depends on
    it waits (check_blindspots): the 02:30 build often runs before the night's transcription lands, and a day with 0
    minutes because the transcript is missing must never read as a day he skipped the story."""
    from common import read_tsv
    audio, tdir = P(cfg, "audio"), P(cfg, "transcripts")
    known = {r["id"]: day(r["upload_date"]) for r in con.execute("SELECT id, upload_date FROM videos") if r["upload_date"]}
    have = set(known) | {p.stem for p in tdir.glob("*.json") if "." not in p.stem}
    for vid in list(have):
        mp = audio / f"{vid}.meta.json"
        try:
            tw = json.loads(mp.read_text(encoding="utf-8")).get("twitch_vod_id") if mp.exists() else None
        except (OSError, ValueError):
            tw = None
        if tw:
            have.add(f"v{str(tw).lstrip('v')}")
    out: set[str] = set()
    today = today or dt.date.today()
    for r in read_tsv(P(cfg, "logs") / "inventory.tsv"):
        if r.get("id") in have:
            continue
        d = r.get("date") or ""
        if not d and str(r.get("timestamp") or "").isdigit():
            d = dt.datetime.fromtimestamp(int(r["timestamp"]), dt.timezone.utc).strftime("%Y%m%d")
        if d:
            out.add(day(d))
            continue
        # no date yet (download.py looks it up): Twitch numbers rise over time, so it streamed on or after the day of
        # the newest transcribed VOD with a lower number; every day from that one on waits
        num = r["id"][1:] if r["id"][:1] == "v" else ""
        older = [dd for v, dd in known.items()
                 if num.isdigit() and v[:1] == "v" and v[1:].isdigit() and int(v[1:]) < int(num)]
        if older:
            d0 = dt.date.fromisoformat(max(older))
            out |= {(d0 + dt.timedelta(days=i)).isoformat() for i in range((today - d0).days + 1)}
    for p in audio.glob("*.info.json"):
        vid = p.name.split(".")[0]
        if vid in have:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8")).get("upload_date")
        except (OSError, ValueError):
            d = None
        if d:
            out.add(day(d))
    return out


def stream_days(con, waiting: set[str] = frozenset()) -> dict[str, float]:
    """Hours streamed per day (the archive's streams), so 'he did not talk about it' only counts days he was live.
    Only days whose streams are all transcribed: the days in `waiting` (untranscribed_days) are left out."""
    out: dict[str, float] = defaultdict(float)
    for r in con.execute("SELECT upload_date, duration FROM videos"):
        if day(r["upload_date"]) not in waiting:
            out[day(r["upload_date"])] += (r["duration"] or 0) / 3600
    return dict(out)


POLITICAL = ("news_politics", "israel_palestine", "war_and_foreign_policy")
COMMUNITY = ("Hasan_Piker", "LivestreamFail", "Destiny")      # his own subreddit and the two that follow him most


def topics_by_day(state: dict, entries: list[dict]) -> dict[str, Counter]:
    """His minutes per story (or topic label, when it has no story) per day, leaving out his own life and the stream."""
    out: dict[str, Counter] = defaultdict(Counter)
    for e in entries:
        if e["kind"] == "personal_or_stream":
            continue
        sid = story_of(state, e)
        name = state["stories"][sid]["title"] if sid in state["stories"] else e["label"]
        out[e["date"]][(sid if sid in state["stories"] else None, name)] += e["minutes"]
    return out


def evidence(r: dict, summary: dict, day_topics: dict, live: dict, sid: str) -> dict:
    """What a blindspot card shows: Reddit volume (comments first where they exist), his minutes, the mention check,
    his chat, and what he covered instead on the days it peaked."""
    rd = r["reddit"]
    # its biggest days by posts about it (the measure the peak uses), and the span of those posts: not the whole
    # compared window, which runs from the first to the last day any subreddit used a keyword
    peaks = sorted(rd["per_day"], key=lambda d: (-rd["per_day"][d], -rd["comments_per_day"].get(d, 0), d))[:3]
    active = sorted(rd["per_day"]) or [r["from"], r["to"]]
    inst: Counter = Counter()
    for d in peaks:
        for k, m in day_topics.get(d, {}).items():
            if k[0] != sid:
                inst[k] += m
    lines = r.get("lines") or {}
    return {"status": r["status"], "from": active[0], "to": active[-1], "days": len(rd["per_day"]),
            "compared_days": r["days"], "comments_from": r["comments_from"],
            "posts": rd["distinct"], "posts_raw": rd["raw"], "matched": r["raw"]["raw"], "comments": rd["comments"],
            "by_sub": rd["by_sub"], "comments_by_sub": rd["comments_period"]["comments_by_sub"],
            "posts_period": rd["posts_period"], "comments_period": rd["comments_period"],
            "score": rd["score"], "top_score": rd["top_score"], "peak": rd["peak"], "top": rd["top"],
            "per_day": rd["per_day"], "comments_per_day": rd["comments_per_day"],
            "hasan_minutes": summary["on_both"]["hasan_minutes"], "hasan_total": summary["hasan_minutes"],
            "lines": {"total": lines.get("total", 0), "checked": lines.get("checked", 0),
                      "mentions": lines.get("mentions", [])},
            "chat": r.get("chat") or {"n": 0, "examples": []},
            "instead": {"days": sorted(peaks), "hours": round(sum(live.get(d, 0) for d in peaks), 1),
                        "topics": [{"id": k[0], "title": k[1], "minutes": round(m, 1)} for k, m in inst.most_common(3)]},
            "late": r.get("late") if r["status"] == "late" else None}


def build_stories(cfg, st: dict, con, entries: list[dict], reddit: dict | None,
                  run_claude: bool = True) -> tuple[list[dict], dict]:
    state = stories_state(cfg)
    waiting = untranscribed_days(cfg, con)
    live = stream_days(con, waiting)
    orx, oby = orbit_matcher(st)
    said = hasan_mentions(con, state["stories"])
    by_story: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        sid = story_of(state, e)
        if sid != "none" and sid in state["stories"]:
            by_story[sid].append(e)
    covered: dict[str, set] = defaultdict(set)      # day -> subreddits with data
    totals = reddit["totals"] if reddit else {}
    for sub, days in totals.items():
        for d in days:
            covered[d].add(sub)
    broad = {b.lower() for b in st["broad_subs"]}
    covered_broad = {d for d, subs in covered.items() if {x.lower() for x in subs} & broad}
    summaries, details = [], {}
    verify: dict[str, list[str]] = {}      # badged stories still to check against every transcript line
    pre: dict[str, dict] = {}              # possible plain blindspots, for check_blindspots
    for sid, s in state["stories"].items():
        es = by_story.get(sid, [])
        mins: Counter = Counter()
        for e in es:
            mins[e["date"]] += e["minutes"]
        rs = (reddit or {}).get("stories", {}).get(sid) if reddit else None
        rday: Counter = Counter()
        by_sub: dict[str, int] = {}
        share_sub: dict[str, float] = {}
        if rs:
            for sub, days in rs["days"].items():
                by_sub[sub] = sum(days.values())
                for d, k in days.items():
                    rday[d] += k
        reddit_n = sum(by_sub.values())
        hasan_min = round(sum(mins.values()), 1)
        # the story itself only: a name in some Reddit title that matched its keywords is not enough
        # (a r/dsa post that mentions Dolly Parton does not make her death a DSA story)
        blob = " \n ".join([s["title"], s["summary"], *s["keywords"], *(e["label"] for e in es)])
        who: dict[str, list[str]] = {}
        if orx is not None:
            for m in orx.finditer(blob):
                o = oby[m.group(0).lower()]
                if o["name"] not in who.setdefault(o["group"], []):
                    who[o["group"]].append(o["name"])
        floor = st["orbit_story_min_reddit"] if who.get("orbit") or who.get("proximity") else st["story_min_reddit"]
        if hasan_min < st["story_min_minutes"] and reddit_n < floor:
            continue
        days_all = sorted(set(mins) | set(rday))
        first, last = days_all[0], days_all[-1]
        # How much of each community's talk it was: mentions per 1,000 posts and comments over the story's window
        # (first to last day it came up anywhere), counting only days that subreddit has data for
        window = lambda sub: sum(n for d, n in totals.get(sub, {}).items() if first <= d <= last)
        for sub in totals:
            den = window(sub)
            if den:
                share_sub[sub] = by_sub.get(sub, 0) / den
        groups = {}
        for g, subs in GROUPS.items():
            den = sum(window(sub) for sub in subs if sub in totals)
            if den:
                num = sum(by_sub.get(sub, 0) for sub in subs)
                groups[g] = {"mentions": num, "per_1000": round(1000 * num / den, 2)}
        # Badges compare like with like: only days that have both Reddit data and a stream
        both = [d for d in days_all if d in covered and d in live]
        hasan_on_both = sum(mins[d] for d in both)
        reddit_on_both = sum(rday[d] for d in both)
        mentions = said.get(sid, [])
        said_on_both = sum(1 for m in mentions if m[0] in both)
        community = {sub: by_sub[sub] for sub in COMMUNITY if by_sub.get(sub)}
        # under 3 minutes and at most 2 passing mentions on the days compared, and never a story he covered at length
        # some other time (the Reddit data has gaps; a story he spent hours on is not a blindspot)
        quiet_time = hasan_on_both < 3 and hasan_min < 10
        quiet = quiet_time and said_on_both <= 2 and len(mentions) <= 6
        # the general-audience yardstick: only the broad subreddits, on days they have data and he streamed
        both_broad = [d for d in days_all if d in covered_broad and d in live]
        # posts only: the thresholds were set on post counts; broad-sub comments (pulled since 2026-11-26) would
        # multiply them and badge stories that only got comment-section chatter
        broad_days = (rs or {}).get("post_days") if (rs or {}).get("post_days") is not None else (rs or {}).get("days")
        broad_by_sub = {sub: sum(n for d, n in days.items() if d in both_broad)
                        for sub, days in (broad_days or {}).items() if sub.lower() in broad}
        broad_on_both = sum(broad_by_sub.values())
        badge = None
        if who.get("orbit") and quiet and both and reddit_on_both >= st["orbit_min_reddit"]:
            badge = "close_to_home"
        elif who.get("proximity") and quiet and both and reddit_on_both >= st["orbit_min_reddit"]:
            badge = "proximity_gap"
        elif hasan_on_both >= 60 and reddit_on_both < 30 and len(both) >= 2:
            badge = "stream_focus"
        if badge in ("close_to_home", "proximity_gap"):
            verify[sid] = both
        elif badge is None and quiet_time and len(both_broad) >= 3 and s["kind"] in POLITICAL:
            # a possible plain blindspot (only political and world stories: a celebrity death he skipped tells nobody
            # anything). Raw keyword counts never decide it: check_blindspots reads every post and transcript hit.
            pre[sid] = {"days": both_broad, "mins": {d: m for d, m in mins.items() if m}}
        tags = state.get("tags", {}).get(sid)
        quotes = sorted((dict(q, video_id=e["video_id"], date=e["date"]) for e in es for q in e["quotables"]),
                        key=lambda q: q["date"], reverse=True)
        positions = sorted((dict(p, video_id=e["video_id"], date=e["date"]) for e in es for p in e["positions"]),
                           key=lambda p: (p["date"], p["t"]))
        top = sorted((rs or {}).get("top", []), key=lambda x: -x["score"])
        tops, seen = [], set()
        for x in top:
            if x["url"] not in seen and clean_example(x["title"][:200]):
                seen.add(x["url"])
                tops.append({**x, "group": GROUP_OF.get(x["sub"].lower(), "Other")})
            if len(tops) >= 12:
                break
        summaries.append({"id": sid, "title": s["title"], "kind": s["kind"], "summary": s["summary"], "first": first,
                          "last": last, "hasan_minutes": hasan_min, "streams": len({e["video_id"] for e in es}),
                          "hasan_days": {d: round(m, 1) for d, m in sorted(mins.items())},
                          "reddit_mentions": reddit_n, "groups": groups, "badge": badge,
                          "quote": quotes[0] if quotes else None, "who": who, "said": len(mentions),
                          "community": community, "tags": tags,
                          "on_both": {"days": len(both), "hasan_minutes": round(hasan_on_both, 1), "said": said_on_both,
                                      "reddit": reddit_on_both, "broad": broad_on_both, "broad_by_sub": broad_by_sub}})
        details[sid] = {"id": sid, "title": s["title"], "kind": s["kind"], "summary": s["summary"],
                        "keywords": s["keywords"], "hasan_days": {d: round(m, 1) for d, m in sorted(mins.items())},
                        "reddit_days": dict(sorted(rday.items())), "by_sub": dict(sorted(by_sub.items(), key=lambda x: -x[1])),
                        "per_1000_sub": {k: round(1000 * v, 2) for k, v in sorted(share_sub.items(), key=lambda x: -x[1])},
                        "groups": groups, "badge": badge, "who": who, "community": community, "tags": tags,
                        "said": [{"date": m[0], "video_id": m[1], "t": m[2], "text": m[3]} for m in mentions[-25:]],
                        "said_total": len(mentions),
                        "segments": sorted(({"video_id": e["video_id"], "date": e["date"], "t": e["start"],
                                             "minutes": e["minutes"], "label": e["label"]} for e in es),
                                           key=lambda x: (x["date"], x["t"])),
                        "quotes": quotes[:12], "positions": positions[-30:], "reddit_top": tops,
                        "all_positions": positions}
    # Plain blindspots: the volume test on every keyword match is an upper bound (Claude can only remove posts), so
    # only stories that pass it on raw matches are checked
    posts_by = broad_posts(cfg, st, state["stories"], set(pre)) if pre else {}
    threads = thread_comments(cfg, st) if pre else ({}, set())
    cands = {}
    for sid, c in pre.items():
        days = set(c["days"])
        raw = [x for x in posts_by.get(sid, []) if x["date"] in days]
        if volume(st, raw, threads[0], days, threads[1], state["stories"][sid]["keywords"])["pass"]:
            cands[sid] = c
    # Last check before a "he ignored it" badge goes up: search every transcript line, by any speaker and with loose
    # spelling. Orbit and proximity: more than 2 hits on the compared days, or more than 6 overall, means it did come
    # up: no badge. Plain blindspots: the same limits, on the hits Claude confirmed are about the story.
    aired = aired_mentions(con, state["stories"], set(verify) | set(cands))
    by_id = {x["id"]: x for x in summaries}
    checks = check_blindspots(cfg, st, con, state["stories"], cands, aired, run_claude, posts_by, threads, waiting)
    day_topics = topics_by_day(state, entries)
    for sid, r in checks.items():
        details[sid]["check"] = r
        log.info("blindspot check: %s: %s %s", state["stories"][sid]["title"], r["status"], r["reason"])
        if r["status"] in ("blindspot", "late"):
            ev = evidence(r, by_id[sid], day_topics, live, sid)
            by_id[sid]["badge"] = details[sid]["badge"] = r["status"]
            by_id[sid]["evidence"] = {k: v for k, v in ev.items() if k not in ("per_day", "comments_per_day")}
            by_id[sid]["evidence"]["top"] = ev["top"][:3]
            details[sid]["evidence"] = ev
    # why each one stands out, against his own past coverage of the subject (owner, 2026-12-09)
    shown = [sid for sid, r in checks.items() if r["status"] in ("blindspot", "late")]
    for sid, w in blindspot_why(cfg, st, shown, by_id, details, run_claude).items():
        details[sid]["evidence"]["why"] = w
        by_id[sid]["evidence"]["why"] = {**{k: w[k] for k in ("stake", "side", "text")}, "record": w["record"][:4]}
        checks[sid]["why"] = {k: w.get(k) for k in ("stake", "side", "text", "cites", "checked")}
    save_json(work_dir(cfg) / "blindspots.json", {"generated": dt.datetime.now().isoformat(timespec="seconds"),
                                                  "candidates": {sid: {"title": state["stories"][sid]["title"], **r}
                                                                 for sid, r in checks.items()}})
    for sid, days in verify.items():
        hits = aired.get(sid, [])
        on = sum(1 for h in hits if h[0] in set(days))
        details[sid]["aired"] = {"total": len(hits), "on_compared_days": on,
                                 "examples": [{"date": h[0], "video_id": h[1], "t": h[2], "speaker": h[3], "text": h[4]}
                                              for h in hits[:8]]}
        if on > 2 or len(hits) > 6:
            by_id[sid]["badge"] = details[sid]["badge"] = None
    summaries.sort(key=lambda s: (s["last"], s["hasan_minutes"] + s["reddit_mentions"] / 20), reverse=True)
    return summaries, details


def build_quiz(cfg, stories: list[dict], details: dict, chatvs: list[dict], receipts: list[dict]) -> dict:
    who, more, first = [], [], []
    for sid, d in details.items():
        for q in d["quotes"][:3]:
            who.append({"text": q["quote"], "answer": "hasan", "date": q["date"], "story": d["title"],
                        "link": f"watch.html?v={q['video_id']}&t={int(q['t'])}"})
        for x in d["reddit_top"][:2]:
            if 6 <= len(x["title"].split()) <= 40:
                who.append({"text": x["title"], "answer": "reddit", "date": x["date"], "story": d["title"],
                            "source": f"r/{x['sub']}", "link": x["url"]})
    for c in chatvs:
        for e in c["examples"]:
            if len(e.split()) >= 5:
                who.append({"text": e, "answer": "chat", "date": c["date"], "story": c["title"],
                            "link": f"watch.html?v={c['video_id']}&t={int(c['start'])}"})
    big = [s for s in stories if s["hasan_minutes"] >= 10]
    big.sort(key=lambda s: s["hasan_minutes"])
    for i in range(len(big)):
        for j in range(i + 1, len(big)):
            a, b = big[i], big[j]
            if b["hasan_minutes"] >= 2 * a["hasan_minutes"] and len(more) < 400:
                more.append({"a": {"id": a["id"], "title": a["title"], "minutes": a["hasan_minutes"]},
                             "b": {"id": b["id"], "title": b["title"], "minutes": b["hasan_minutes"]}})
    for r in receipts:
        first.append({"id": r["id"], "title": r["title"], "a": r["a"], "b": r["b"]})
    return {"who": who, "more": more, "first": first}


def attention(stories: list[dict]) -> dict:
    """Selective attention: for each type of event, how many stories with each side as the actor he covered (3+
    minutes, or said its keywords 5+ times), and his total minutes. Counts, never just percentages."""
    out: dict[str, dict] = {}
    for s in stories:
        t = s.get("tags") or {}
        if not t.get("world_event") or t.get("event_type") == "other" or t.get("actor_bloc") not in BLOCS:
            continue
        cell = out.setdefault(t["event_type"], {}).setdefault(t["actor_bloc"], {"stories": 0, "covered": 0, "minutes": 0.0, "ids": []})
        cell["stories"] += 1
        cell["covered"] += 1 if s["hasan_minutes"] >= 3 or s["said"] >= 5 else 0
        cell["minutes"] = round(cell["minutes"] + s["hasan_minutes"], 1)
        cell["ids"].append(s["id"])
    return out


def publish(cfg, st: dict, con, entries: list[dict], reddit: dict | None, chatvs: list[dict],
            run_claude: bool = True) -> dict:
    od = out_dir(cfg)
    stories, details = build_stories(cfg, st, con, entries, reddit, run_claude)
    sd = od / "stories"
    sd.mkdir(exist_ok=True)
    for sid, d in details.items():
        save_json(sd / f"{sid}.json", {k: v for k, v in d.items() if k != "all_positions"})
    for p in sd.glob("*.json"):
        if p.stem not in details:
            p.unlink()
    weeks: dict[str, Counter] = defaultdict(Counter)
    for s in stories:
        for d, m in s["hasan_days"].items():
            wk = dt.date.fromisoformat(d)
            weeks[(wk - dt.timedelta(days=(wk.weekday() + 1) % 7)).isoformat()][s["id"]] += m
    timeline = [{"week": w, "top": [{"id": sid, "minutes": round(m, 1)} for sid, m in c.most_common(8)]}
                for w, c in sorted(weeks.items())]
    covered = sorted({d for days in (reddit or {}).get("totals", {}).values() for d in days})
    now = dt.datetime.now().isoformat(timespec="seconds")
    save_json(od / "stories.json", {"generated": now, "stories": stories, "timeline": timeline,
                                    "reddit_days": covered, "groups": GROUPS,
                                    "stream_days": stream_days(con, untranscribed_days(cfg, con)),
                                    "attention": attention(stories), "blocs": BLOCS,
                                    "orbit": [{k: o[k] for k in ("name", "group", "tie")} for o in orbit_list(st)]})
    # "Where he stood": every position he stated on a story, in order (documented, not judged; no approval needed:
    # each line is his exact words with a link, and the one-sentence summary is labelled as Claude's)
    timelines = []
    for sid, d in details.items():
        ps = d["all_positions"]
        if len(ps) >= 3 and len({p["date"] for p in ps}) >= 2:
            timelines.append({"story": sid, "title": d["title"], "kind": d["kind"], "first": ps[0]["date"],
                              "last": ps[-1]["date"], "positions": ps[-40:]})
    timelines.sort(key=lambda t: (t["last"], len(t["positions"])), reverse=True)
    save_json(od / "timelines.json", {"generated": now, "timelines": timelines})
    chatvs = sorted(chatvs, key=lambda c: c["date"], reverse=True)
    save_json(od / "chatvs.json", {"generated": now, "moments": chatvs})
    n = publish_receipts(cfg)
    receipts = load_json(od / "receipts.json", {}).get("receipts", [])
    save_json(od / "quiz.json", {"generated": now, **build_quiz(cfg, stories, details, chatvs, receipts)})
    return {"stories": len(stories), "chatvs": len(chatvs), "receipts": n}


# ---------------------------------------------------------------- run
def run(cfg, steps: set[str] | None = None) -> dict:
    """Receipts first (owner, 2026-11-30: "give it higher prio and look across all weeks"): themes and passes C and D
    run on the stories and positions earlier runs indexed, before topics, stories and tags use any of the shared
    Claude limit. A usage limit anywhere skips the Claude steps after it, as before; positions indexed tonight are
    checked for receipts on the next run. The older streams' topics get their own share in the topics step and
    whatever is left at the very end."""
    st = settings(cfg)
    lock = single_run(cfg)
    if lock is None:
        return {"stopped": "busy: another features run is going"}
    con = reel.public_db(cfg)
    report, limit = {}, None
    try:
        steps = steps or {"topics", "stories", "reddit", "receipts", "chatvs", "publish"}
        entries = topic_entries(cfg, st, con)
        if "receipts" in steps:
            n, limit = run_themes(cfg, st, entries, st["themes_max_requests"])
            report["themes"] = {"batches": n, "themes": len(themes_state(cfg)["themes"])}
            if not limit:
                limit = run_receipts(cfg, st, con, entries)
            q = load_json(queue_path(cfg), {})
            report["receipts"] = Counter(r["status"] for r in q.values())
        older_reqs = []
        if "topics" in steps and not limit:
            reqs = topic_requests(st, con)
            # the older streams (YouTube re-uploads, 2026-11-29) only after every newer part, at their own cap
            older = {r[0] for r in con.execute("SELECT id FROM videos WHERE embed_type='youtube'")}
            new = [r[:4] for r in reqs if r[4]["video_id"] not in older]
            older_reqs = [r[:4] for r in reqs if r[4]["video_id"] in older]
            n, limit = ask(cfg, st, "topics", new, st["topics_max_requests"])
            if not limit and not any(not reel.usable(reel.cache_get(cfg, "topics", r[0])) for r in new):
                m, limit = ask(cfg, st, "topics", older_reqs,
                               min(st["older_topics_max_requests"], st["topics_max_requests"] - n))
                n += m
            else:
                older_reqs = []              # newer parts still waiting: no leftover turn for the older ones either
            report["topics"] = {"answered": n, "parts": len(reqs),
                                "done": sum(1 for r in reqs if reel.usable(reel.cache_get(cfg, "topics", r[0])))}
            if n:
                entries = topic_entries(cfg, st, con)
        titles = reddit_top_titles(st) if ("stories" in steps and not limit) else []
        if "stories" in steps and not limit:
            n, limit = run_stories(cfg, st, entries, titles, st["stories_max_requests"])
            report["stories"] = {"batches": n, "stories": len(stories_state(cfg)["stories"])}
        if "stories" in steps and not limit:
            n, limit = run_tags(cfg, st, st["tags_max_requests"])
            report["tags"] = {"batches": n}
        reddit = scan_reddit(cfg, st, stories_state(cfg)["stories"]) if "reddit" in steps or "publish" in steps else None
        cands = chat_candidates(cfg, st, con, entries) if ("chatvs" in steps or "publish" in steps) else []
        chatvs, why = chatvs_items(cfg, st, con, cands, run_claude="chatvs" in steps and not limit)
        limit = limit or why
        report["chatvs"] = {"candidates": len(cands), "kept": len(chatvs)}
        if "publish" in steps:
            report["published"] = publish(cfg, st, con, entries, reddit, chatvs, run_claude=not limit)
        if older_reqs and not limit:
            # the older streams again with what is left, after every other step had its turn (2026-11-30)
            m, limit = ask(cfg, st, "topics", older_reqs, st["older_topics_leftover_requests"])
            report["topics"]["answered"] += m
            report["topics"]["older_leftover"] = m
            report["topics"]["done"] = sum(1 for r in reqs if reel.usable(reel.cache_get(cfg, "topics", r[0])))
    finally:
        con.close()
        lock.close()
    report["stopped"] = "usage limit" if limit else None
    return report


def status(cfg) -> None:
    st = settings(cfg)
    con = reel.public_db(cfg)
    try:
        reqs = topic_requests(st, con)
        done = sum(1 for r in reqs if reel.usable(reel.cache_get(cfg, "topics", r[0])))
        print(f"topics: {done}/{len(reqs)} stream parts indexed")
        state = stories_state(cfg)
        print(f"stories: {len(state['stories'])}, {len(state['assigned'])} labels and Reddit titles placed")
        print(f"reddit files: {len(reddit_files(st))} ({st['reddit_dir'] or 'features.reddit_dir not set'})")
        ts = themes_state(cfg)
        print(f"themes: {len(ts['themes'])}, {sum(1 for t in ts['assigned'].values() if t != 'none')} of "
              f"{len(ts['assigned'])} stories placed in one")
        q = load_json(queue_path(cfg), {})
        print("receipts:", dict(Counter(r["status"] for r in q.values())) or "none yet")
        od = out_dir(cfg)
        for name in ("stories", "chatvs", "receipts", "quiz"):
            p = od / f"{name}.json"
            print(f"published {name}.json: {p.stat().st_size // 1024} KB" if p.exists() else f"published {name}.json: not yet")
    finally:
        con.close()


def review(cfg) -> None:
    """What is published now (pull one down with `receipts reject ID`)."""
    q = load_json(queue_path(cfg), {})
    for r in sorted(q.values(), key=lambda r: r["found"]):
        if not is_published(r):
            continue
        print(f"\n[{r['id']}] {r['title']}  ({r['kind']}, check confidence {r['confidence']}, "
              f"approved by {r.get('decided_by', 'check')})")
        print(f"  {r['a']['date']}: \"{r['a']['quote']}\"\n  {r['b']['date']}: \"{r['b']['quote']}\"")
        print(f"  then: {r['then_said']}\n  now:  {r['now_said']}\n  context: {r['context']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("run")
    for name in ("topics", "stories", "reddit", "chatvs", "publish"):
        sub.add_parser(name)
    rp = sub.add_parser("receipts")
    rp.add_argument("action", nargs="?", default="find", choices=["find", "review", "approve", "reject", "reset"])
    rp.add_argument("ids", nargs="*")
    rp.add_argument("--note", default="")
    a = ap.parse_args()
    cfg = load_config()
    make_dirs(cfg)
    if a.cmd == "status":
        return status(cfg)
    if a.cmd == "receipts" and a.action != "find":
        if a.action == "review":
            return review(cfg)
        for rid in a.ids:
            r = decide(cfg, rid, {"approve": "approved", "reject": "rejected", "reset": "pending"}[a.action], a.note)
            print(rid, r["status"], r["title"])
        return
    steps = {"run": None, "topics": {"topics"}, "stories": {"stories"}, "reddit": {"reddit"},
             "receipts": {"receipts"}, "chatvs": {"chatvs"}, "publish": {"publish"}}[a.cmd]
    print(json.dumps(run(cfg, steps), indent=1, default=dict))


if __name__ == "__main__":
    sys.exit(main())
