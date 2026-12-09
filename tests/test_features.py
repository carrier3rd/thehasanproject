"""Featured content (features.py): topics, stories against Reddit, receipts and their review queue, Chat vs Hasan, the
quiz, and the site endpoints. Claude is faked; nothing leaves the machine."""
import datetime as dt
import json
import re
import sqlite3
import zipfile
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import features
import reel

EARLY = "Rent control is the only real answer to the housing crisis in this country"      # yt video, 2026-10-20
LATE = "Honestly rent control does not work and we should just build way more housing"     # v1001, 2026-11-01
NAZI = "This rent control landlord is acting like a total nazi about the whole thing"     # never quotable


class FakeClaude:
    def __init__(self):
        self.calls, self.limit, self.limit_on = [], False, set()

    def __call__(self, args, input=None, env=None, **kw):
        system = args[args.index("--system-prompt") + 1]
        self.calls.append((system[:40], input))
        if self.limit or system in self.limit_on:
            out = {"type": "result", "subtype": "error", "is_error": True, "result": "Claude usage limit reached"}
            return NS(returncode=0, stdout=json.dumps(out) + "\n", stderr="")
        if system == features.TOPIC_RUBRIC:
            lines = [l.split("Hasan: ", 1)[1] for l in input.splitlines() if " Hasan: " in l and "rent control" in l.lower()]
            body = {"topics": [{"label": "Rent control debate", "kind": "news_politics", "start": 0, "end": 60, "minutes": 12,
                                "people": [], "positions": [{"position": "He takes a view on rent control.", "quote": q}
                                                            for q in lines if q != NAZI],
                                "quotables": [{"quote": q} for q in lines]}]} if lines else {"topics": []}
        elif system == features.STORY_RUBRIC:
            items = [l.split(" | ", 3) for l in input.split("New items (item | date | source | text):\n", 1)[1].splitlines()]
            pick = lambda t: "n1" if "rent" in t.lower() else "n2" if "frogan" in t.lower() else "none"
            body = {"assign": [{"item": int(i), "story": pick(text)} for i, _, _, text in items],
                    "new": [{"key": "n1", "title": "Rent control fight", "kind": "news_politics",
                             "summary": "Arguments over rent control.", "keywords": ["rent control", "war"]},
                            {"key": "n2", "title": "Frogan copyright lawsuit", "kind": "streamers_and_internet",
                             "summary": "A streamer is sued over a reaction video.", "keywords": ["Frogan"]}]}
        elif system == features.TAG_RUBRIC:
            rows = [l.split(" | ") for l in input.splitlines()[1:]]
            body = {"tags": [{"id": int(r[0]), "world_event": "Rent" in r[1], "event_type": "human_rights_abuses",
                              "actor": "US", "actor_bloc": "us_and_allies", "target": "renters"} for r in rows]}
        elif system == features.THEME_RUBRIC:
            items = [l.split(" | ") for l in input.split("Stories (item | dates | title | summary):\n", 1)[1].splitlines()]
            body = {"assign": [{"item": int(r[0]), "theme": "t1" if "rent" in r[2].lower() else "none"} for r in items],
                    "new": [{"key": "t1", "title": "Housing and rent policy", "summary": "What should be done about rents."}]}
        elif system == features.RECEIPT_RUBRIC:
            rows = [l for l in input.splitlines() if re.match(r"^\d+ \| ", l)]
            a = next(int(r.split(" | ")[0]) for r in rows if EARLY in r)
            b = next(int(r.split(" | ")[0]) for r in rows if LATE in r)
            body = {"pairs": [{"a": a, "b": b, "kind": "reversal", "question": "Does rent control work?", "strength": 4,
                               "why": "opposite answers"}]}
        elif system == features.RVERIFY_RUBRIC:
            body = {"confirmed": True, "why": "both sincere", "title": "On whether rent control works",
                    "then_said": "He called it the only answer.", "now_said": "He said it does not work.",
                    "context": "", "confidence": "high"}
        elif system == features.CHATVS_RUBRIC:
            sample = input.split("CHAT SAMPLE\n", 1)[1].splitlines()
            texts = [l.split("] ", 1)[1] for l in sample if "] " in l]
            body = {"keep": True, "kind": "pushback", "title": "Chat disagrees about rent", "hasan_said": "He made a point.",
                    "chat_said": "Chat said he was wrong.", "quote": "not a real line", "examples": texts[:2] + ["made up message"],
                    "clip_start": 60, "clip_end": 180}
        else:
            raise AssertionError("unexpected prompt: " + system[:60])
        out = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(body),
               "structured_output": body, "stop_reason": "end_turn"}
        return NS(returncode=0, stdout=json.dumps(out) + "\n", stderr="")


def reddit_zip(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(path.stem + ".jsonl", "".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture()
def feat(project, tmp_path, monkeypatch):
    import shutil
    from common import load_config
    root, _ = project
    alt = tmp_path / "proj"
    shutil.copytree(root, alt)
    pub = sqlite3.connect(alt / "public.db")
    pub.executemany("INSERT INTO turns(video_id, start, end, speaker, low_confidence, is_media, text) VALUES(?,?,?,?,0,0,?)",
                    [("ytABCDEFGH1", 40, 46, "Hasan", EARLY), ("v1001", 200, 206, "Hasan", LATE),
                     ("v1001", 210, 216, "Hasan", NAZI)])
    chat = [("v1001", 60 + i * 0.5, f"user{i}", "nah that's just wrong and you know it" if i % 2 else
             "that's not true lol, look it up") for i in range(40)]
    chat += [("v1001", 300 + i * 2, f"calm{i}", "good stream today") for i in range(90)]      # the stream's usual minutes
    chat += [("v1001", 63, "hater", "you are wrong you nazi")]                   # hateful: never an example
    pub.executemany("INSERT INTO chat(video_id, t, author, badges, first_msg, subscriber, text, deleted, kind) "
                    "VALUES(?,?,?,'',0,0,?,0,'msg')", chat)
    pub.commit()
    pub.close()
    rd = tmp_path / "reddit_pulls"
    day = 1793500000                         # 2026-11-01 (UTC)
    reddit_zip(rd / "wk" / "2026-10-19_to_2026-11-02" / "r_LivestreamFail_posts_2026-10-19_to_2026-11-02.zip",
               [{"id": "p1", "title": "Hasan flips on rent control, chat goes wild about it", "selftext": "", "score": 900,
                 "num_comments": 40, "permalink": "/r/LivestreamFail/comments/p1/x/", "created_utc": day, "author": "redditor_one"},
                {"id": "p4", "title": "Frogan loses default judgment in the copyright lawsuit", "selftext": "", "score": 700,
                 "num_comments": 90, "permalink": "/r/LivestreamFail/comments/p4/z/", "created_utc": day, "author": "redditor_four"},
                {"id": "p2", "title": "Unrelated clip of a streamer falling off a chair", "selftext": "", "score": 50,
                 "num_comments": 2, "permalink": "/r/LivestreamFail/comments/p2/y/", "created_utc": day, "author": "redditor_two"},
                {"id": "p3", "title": "Removed post about rent control", "selftext": "", "score": 5000, "num_comments": 1,
                 "permalink": "/r/x/", "created_utc": day, "removed_by_category": "moderator", "author": "redditor_three"}])
    reddit_zip(rd / "wk" / "2026-10-19_to_2026-11-02" / "r_Destiny_comments_2026-10-19_to_2026-11-02.zip",
               [{"id": f"c{i}", "body": "rent control is bad policy" if i < 3 else "anyway", "created_utc": day,
                 "author": "dgger"} for i in range(10)] +
               [{"id": f"f{i}", "body": "why is nobody talking about frogan getting sued", "created_utc": day,
                 "author": "dgger"} for i in range(25)])
    cfg = load_config(alt / "config.yaml")
    cfg["reel"] = {**(cfg.get("reel") or {}), "backend": "subscription", "cli_workers": 1}
    cfg["features"] = {"reddit_dir": str(rd), "part_min_lines": 1, "receipt_min_positions": 2, "story_min_minutes": 1,
                       "chatvs_min_pushback": 5, "chatvs_per_stream": 2, "cli_workers": 1,
                       "orbit": [{"name": "Frogan", "group": "orbit", "tie": "moderate", "variants": ["Frogan"]},
                                 {"name": "Nobody", "group": "proximity", "tie": "loose", "variants": ["Zz"]}]}
    fake = FakeClaude()
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-reach-claude")
    return cfg, fake


def published(cfg, name):
    return json.loads((features.out_dir(cfg) / f"{name}.json").read_text())


def test_run_builds_every_feature(feat):
    cfg, fake = feat
    report = features.run(cfg)
    assert report["stopped"] is None
    # receipts run first, on what earlier runs indexed: the first run has no stories yet, the second finds the pair
    assert not any(c[0] == features.RECEIPT_RUBRIC[:40] for c in fake.calls)
    assert features.run(cfg)["stopped"] is None
    kinds = [c[0] for c in fake.calls]
    assert any(k == features.TOPIC_RUBRIC[:40] for k in kinds) and any(k == features.RVERIFY_RUBRIC[:40] for k in kinds)
    # the story is placed in a theme; a one-story theme with few positions adds nothing, so only the story is asked
    ts = features.themes_state(cfg)
    assert [t["title"] for t in ts["themes"].values()] == ["Housing and rent policy"]
    assert kinds.count(features.THEME_RUBRIC[:40]) == 1 and kinds.count(features.RECEIPT_RUBRIC[:40]) == 1
    # stories: the keyword "war" is too generic and is dropped; removed Reddit posts never count or show
    state = features.stories_state(cfg)
    [sid] = [k for k, v in state["stories"].items() if v["title"] == "Rent control fight"]
    assert state["stories"][sid]["keywords"] == ["rent control"]
    pub = published(cfg, "stories")
    [s] = [x for x in pub["stories"] if x["id"] == sid]
    # close to home: someone on the orbit list, his subreddits talking, Hasan silent on a day he streamed
    [f] = [x for x in pub["stories"] if x["title"] == "Frogan copyright lawsuit"]
    assert f["badge"] == "close_to_home" and f["who"] == {"orbit": ["Frogan"]} and f["said"] == 0
    assert f["community"] == {"LivestreamFail": 1, "Destiny": 25} and f["on_both"]["reddit"] == 26
    assert s["badge"] is None and s["said"] >= 2 and not s["who"]          # he talked about rent control
    assert pub["attention"] == {"human_rights_abuses": {"us_and_allies": {"stories": 1, "covered": 1, "minutes": 24.0, "ids": [sid]}}}
    assert {o["name"] for o in pub["orbit"]} == {"Frogan", "Nobody"} and "variants" not in pub["orbit"][0]
    assert s["hasan_minutes"] == 24 and s["streams"] == 2 and s["reddit_mentions"] == 4      # 1 post + 3 comments
    assert set(s["groups"]) == {"Streamer communities"}
    assert published(cfg, "stories")["stories"]
    detail = json.loads((features.out_dir(cfg) / "stories" / f"{sid}.json").read_text())
    assert [p["title"] for p in detail["reddit_top"]] == ["Hasan flips on rent control, chat goes wild about it"]
    assert all(NAZI not in q["quote"] for q in detail["quotes"])                              # hate words: never quoted
    # receipts confirmed by the second check are published without the owner (decision of 2026-11-29)
    q = features.load_json(features.queue_path(cfg), {})
    [r] = q.values()
    assert r["status"] == "approved" and r["decided_by"] == "check"
    assert r["a"]["quote"] == EARLY and r["b"]["quote"] == LATE
    assert [x["title"] for x in published(cfg, "receipts")["receipts"]] == ["On whether rent control works"]
    # the owner can still pull one down; it stays down on later publishes and runs
    features.decide(cfg, r["id"], "rejected")
    assert published(cfg, "receipts")["receipts"] == []
    features.publish_receipts(cfg)
    assert published(cfg, "receipts")["receipts"] == []
    features.decide(cfg, r["id"], "pending")              # reset: back to the check's verdict (confirmed: published)
    assert len(published(cfg, "receipts")["receipts"]) == 1
    with pytest.raises(ValueError):
        features.decide(cfg, r["id"], "maybe")
    # the check's rejections, and pairs left 'pending' before the change, follow the check's verdict
    assert not features.is_published({"status": "rejected_by_check", "confirmed": False})
    assert features.is_published({"status": "pending", "confirmed": True})
    assert not features.is_published({"status": "pending", "confirmed": False})
    assert not features.is_published({"status": "rejected", "confirmed": True})
    # chat vs hasan: examples are real sampled lines; made-up or hateful ones and unmatched quotes are dropped
    [m] = published(cfg, "chatvs")["moments"]
    assert m["kind"] == "pushback" and m["examples"] and "made up message" not in m["examples"] and m["quote"] == ""
    assert all("nazi" not in e for e in m["examples"]) and m["stats"]["pushback"] >= 20
    quiz = published(cfg, "quiz")
    assert {w["answer"] for w in quiz["who"]} == {"hasan", "chat", "reddit"}
    # nothing public carries a username
    blob = "".join(p.read_text() for p in features.out_dir(cfg).rglob("*.json"))
    for name in ("redditor_one", "redditor_two", "redditor_four", "dgger", "user1", "calm1", "hater", "redditor_three", "Removed post"):
        assert name not in blob
    # a second run with nothing new asks Claude nothing
    n = len(fake.calls)
    features.run(cfg)
    assert len(fake.calls) == n


def test_usage_limit_pauses_and_busy_steps_aside(feat):
    cfg, fake = feat
    fake.limit = True
    assert features.run(cfg)["stopped"] == "usage limit"
    held = features.single_run(cfg)
    if held is not None and hasattr(__import__("os"), "fork"):       # POSIX: a run in progress makes a second one wait
        assert "busy" in features.run(cfg)["stopped"]
    held.close()
    fake.limit = False
    import claude_gate                    # the shared Claude state holds Claude steps off until its retry time...
    assert claude_gate.read()["available"] is False and features.run(cfg)["stopped"] == "usage limit"
    claude_gate._write({"available": True})   # ...then (as if an hour had passed) the next run carries on
    assert features.run(cfg)["stopped"] is None


def test_site_serves_features_and_admin_review(feat):
    from webcore import create_app
    cfg, _ = feat
    features.run(cfg)
    features.run(cfg)                     # receipts go first, so the pair is found on the run after the indexing
    client = TestClient(create_app(cfg, "public"))
    assert client.get("/api/features/stories").status_code == 200
    assert client.get("/api/features/quiz").json()["who"]
    assert client.get("/api/features/secrets").status_code == 404
    sid = client.get("/api/features/stories").json()["stories"][0]["id"]
    assert client.get(f"/api/features/story/{sid}").json()["id"] == sid
    assert client.get("/api/features/story/..%2f..%2fconfig").status_code == 404
    assert client.get("/api/review/receipts").status_code == 404 or "receipts" not in client.get("/api/review/receipts").text
    assert client.post("/api/review/receipts/x", json={"decision": "approved"}).status_code in (404, 405)
    admin = TestClient(create_app(cfg, "admin"))
    [r] = admin.get("/api/review/receipts").json()["receipts"]
    assert admin.post(f"/api/review/receipts/{r['id']}", json={"decision": "approved"}).json()["status"] == "approved"
    assert admin.post("/api/review/receipts/nope", json={"decision": "approved"}).status_code == 404
    assert admin.post(f"/api/review/receipts/{r['id']}", json={"decision": "yes"}).status_code == 400
    assert client.get("/api/features/receipts").json()["receipts"][0]["id"] == r["id"]
    # share links: preview tags for Reddit/Discord/X, then on to the page; unknown or malformed ids are 404s
    page = client.get(f"/s/story/{sid}")
    assert page.status_code == 200 and 'og:title' in page.text and f"url=/spotlight.html?story={sid}" in page.text
    assert f"url=/receipts.html?r={r['id']}" in client.get(f"/s/receipt/{r['id']}").text
    mid = client.get("/api/features/chatvs").json()["moments"][0]["id"]
    assert "Chat vs Hasan:" in client.get(f"/s/moment/{mid}").text
    for bad in ("/s/story/ffffffffff", "/s/receipt/zz", "/s/nope/abcdef12", "/s/moment/<script>"):
        assert client.get(bad).status_code == 404
    # where he stood: every position on the story, in order, each with his exact words
    [t] = client.get("/api/features/timelines").json()["timelines"]
    assert [p["quote"] for p in t["positions"]][0] == EARLY and LATE in [p["quote"] for p in t["positions"]]
    assert "all_positions" not in client.get(f"/api/features/story/{sid}").text
    for page in ("spotlight.html", "receipts.html", "chatvs.html", "quiz.html", "home.html"):
        assert client.get("/" + page).status_code == 200
    assert client.get("/review.html").status_code == 404                     # the review page is admin only
    assert admin.get("/review.html").status_code == 200


def test_fuzzy_names_survive_speech_to_text_spellings():
    import re
    import features
    for kw, heard in [("Ben-Gvir", "you all know Itamar Bengavir"), ("Ben-Gvir", "Itamar Ben-Givir, Bezalel Smotrich"),
                      ("Alex Pretti", "killing two of our neighbors alex pretty renee good")]:
        assert re.search(features.fuzzy_pattern(kw), features.skeleton(heard)), (kw, heard)
    assert features.fuzzy_pattern("Gaza") is None                 # too short to match loosely: exact only
    assert not re.search(features.fuzzy_pattern("Alex Pretti"), features.skeleton("that was pretty good"))


def test_loose_match_needs_whole_words_and_close_spelling():
    # Nov 2026: the skeleton alone joined short common words into a keyword ("story should" -> Starshield)
    assert features.loose_match("Starshield", "This story should be taken seriously, by the way.") is None
    assert features.loose_match("Starshield", "it's true you should see it") is None
    assert features.loose_match("Starshield", "SpaceX built Star Shield for the Pentagon") == "star shield"
    assert features.loose_match("Ben-Gvir", "you all know Itamar Bengavir") == "bengavir"
    assert features.loose_match("Alex Pretti", "killing two of our neighbors alex pretty renee good") == "alex pretty"
    # digits and symbols are what make these keywords specific: exact matching only, never a loose skeleton
    for kw in ("9/11", "Proposition 50", "H-1B visas", "F-35"):
        assert features.fuzzy_pattern(kw) is None and features.loose_match(kw, kw) is None


def _bs_fake(monkeypatch, line_about):
    """A fake `claude -p` for the blindspot check: posts are about the story when the title names Trump; a transcript
    hit is about it when the hit line contains `line_about`."""
    calls = []

    def run(args, input=None, **kw):
        system = args[args.index("--system-prompt") + 1]
        calls.append(system[:30])
        if system == features.BS_POST_RUBRIC:
            rows = [l.split(" | ", 3) for l in input.split("(number | subreddit | date | title):\n", 1)[1].splitlines() if l]
            body = {"about": [int(r[0]) for r in rows if "Trump" in r[3]], "fit": True, "fit_reason": "world news"}
        elif system == features.BS_LINE_RUBRIC:
            hits = re.findall(r"^#(\d+) \|.*?\n.*?\n  >> [^:]+: (.*)$", input, re.M)
            body = {"hits": [{"id": int(i), "about_story": line_about in t, "note": "x"} for i, t in hits]}
        else:
            raise AssertionError("unexpected prompt: " + system[:60])
        out = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(body),
               "structured_output": body, "stop_reason": "end_turn"}
        return NS(returncode=0, stdout=json.dumps(out) + "\n", stderr="")
    monkeypatch.setattr("subprocess.run", run)
    return calls


def _bs_setup(feat, comments_each):
    cfg, _ = feat
    st = features.settings(cfg)
    story = {"title": "Trump's push for US control of Greenland", "summary": "Trump pressed Denmark to sell Greenland.",
             "keywords": ["Greenland"], "kind": "war_and_foreign_policy"}
    days = ["2026-11-05", "2026-11-06", "2026-11-07"]

    def post(pid, sub, d, title, link, h=12, **kw):
        ts = int(dt.datetime.fromisoformat(f"{d}T{h:02d}:00:00+00:00").timestamp())
        return {"id": pid, "sub": sub, "date": d, "ts": ts, "title": title, "score": 100, "comments": 0,
                "url": f"https://www.reddit.com/r/{sub}/comments/{pid}/x/", "link": link, **kw}
    posts = [post("n1", "news", days[0], "Trump says the US must own Greenland", "https://www.apnews.com/a/greenland?utm=x"),
             post("n2", "news", days[0], "Trump: US must own Greenland", "https://apnews.com/a/greenland/amp", h=14),
             post("n3", "news", days[0], "Trump renews demand that Denmark sell Greenland to US", "https://reuters.com/g1"),
             post("n4", "news", days[1], "Greenland's leaders reject Trump offer", "https://bbc.co.uk/g2"),
             post("p1", "politics", days[0], "Trump threatens tariffs on Denmark over Greenland", "https://nyt.com/g3"),
             post("p2", "politics", days[1], "Senators push back on Trump's Greenland plan", "https://wapo.com/g4"),
             post("p3", "politics", days[2], "Trump's Greenland envoy lands in Nuuk", "https://cnn.com/g5"),
             post("p4", "politics", days[1], "Greenland shark found to live 400 years", "https://sci.org/g6"),
             post("m1", "politics", days[0], "Daily Discussion Thread: Trump news", "https://reddit.com/r/politics/m1",
                  thread=True)]
    threads = {pid: {days[0]: comments_each} for pid in ("n1", "n2", "n3", "n4", "p1", "p2", "p3")}
    threads["m1"] = {days[0]: 5000}                       # a generic thread's comments are never this story's
    threads["elsewhere"] = {days[0]: 9000}               # comments in some other thread: not counted
    return cfg, st, story, days, posts, threads


def test_blindspot_volume_dedupes_posts_and_counts_thread_comments(feat):
    cfg, st, story, days, posts, threads = _bs_setup(feat, 160)
    v = features.volume(st, posts, threads, set(days), set(days), story["keywords"])
    cp = v["comments_period"]
    assert v["threads_left_out"] == 1                     # the daily discussion thread
    assert cp["raw"] == 8 and cp["distinct"] == 7         # the AP story posted twice (query string, AMP) counts once
    assert cp["comments"] == 7 * 160 and cp["comments_by_sub"] == {"news": 640, "politics": 480}
    assert cp["breadth"] == 2 and cp["pass"] and v["pass"]
    assert v["posts_period"]["days"] == 0 and not v["posts_period"]["pass"]   # the 100-post rule is not used here
    # the gate: under 1,000 comments in the matched threads is not enough, however many posts
    _, _, _, _, _, few = _bs_setup(feat, 100)
    assert not features.volume(st, posts, few, set(days), set(days), story["keywords"])["pass"]
    # before comment data exists, the owner's post rule applies, on distinct posts
    lots = [dict(p, id=f"{p['id']}{i}", title=f"Trump Greenland w{i}a w{i}b w{i}c {p['id']}", link=f"https://x.org/{p['id']}/{i}",
                 ts=p["ts"] + i) for p in posts[:5] for i in range(30)]
    old = features.volume(st, lots, {}, set(days), set(), story["keywords"])
    assert old["posts_period"]["distinct"] == 150 and old["pass"] and old["comments"] == 0


def test_thread_comments_count_by_link_id(feat, tmp_path):
    cfg, _ = feat
    rd = tmp_path / "pulls"
    day = 1793500000 + 4 * 86400                          # 2026-11-05 (UTC)
    for sub in ("news", "politics", "worldnews", "LivestreamFail"):
        rows = [{"id": f"{sub}{i}", "link_id": "t3_abc" if i < 3 else "t3_zzz", "body": "Greenland Greenland",
                 "created_utc": day} for i in range(5)]
        reddit_zip(rd / "broad" / "2026-11-03_to_2026-11-09" / f"r_{sub}_comments_2026-11-03_to_2026-11-09.zip", rows)
    cfg["features"]["reddit_dir"] = str(rd)
    counts, covered = features.thread_comments(cfg, features.settings(cfg))
    assert counts["abc"] == {"2026-11-05": 12} and counts["zzz"] == {"2026-11-05": 8}
    assert "2026-11-03" in covered and "2026-11-09" in covered


def test_blindspot_check_confirms_mentions_and_spots_late_coverage(feat, monkeypatch):
    cfg, st, story, days, posts, threads = _bs_setup(feat, 160)
    con = reel.public_db(cfg)
    stories = {"g1": story}

    def hit(d, text):
        return (d, "v1001", 1.0 + len(text), "Hasan", text[:200], text)
    aired = {"g1": [hit(days[0], "Greenland is so cold, the shark there lives forever"),
                    hit(days[1], "They want to buy Greenland now, that is insane"),
                    hit("2026-10-01", "Greenland mentioned in some unrelated video")]}
    calls = _bs_fake(monkeypatch, "buy Greenland")
    cands = {"g1": {"days": days, "mins": {}}}
    check = lambda: features.check_blindspots(cfg, st, con, stories, cands, aired, True, {"g1": posts},
                                              (threads, set(days)))["g1"]
    r = check()
    assert r["status"] == "blindspot", r["reason"]
    assert r["reddit"]["distinct"] == 6 and r["reddit"]["comments"] == 1120 and r["raw"]["raw"] == 8
    assert [m["text"][:22] for m in r["lines"]["mentions"]] == ["They want to buy Green"] and r["lines"]["checked"] == 3
    assert r["reddit"]["peak"] == days[0] and r["chat"]["n"] == 0
    ev = features.evidence(r, {"on_both": {"hasan_minutes": 0}, "hasan_minutes": 0}, {}, {}, "g1")
    assert ev["comments"] == 1120 and ev["posts"] == 6 and ev["lines"]["total"] == 3
    n = len(calls)                                        # a second run asks nothing
    check()
    assert len(calls) == n
    # three confirmed mentions more than 3 days after the Reddit peak: covered late, not a blindspot
    aired["g1"] += [hit(f"2026-11-{d}", f"so they still want to buy Greenland, day {d}") for d in (20, 21, 22)]
    r = check()
    assert r["status"] == "late" and r["late"]["days_after_peak"] == 15 and r["late"]["mentions"] == 3
    # three confirmed mentions on the compared days: he covered it
    aired["g1"] = [hit(d, f"they want to buy Greenland ({d})") for d in days]
    r = check()
    assert r["status"] == "rejected" and "came up on stream" in r["reason"]
    con.close()


def test_untranscribed_stream_days_are_not_compared(feat):
    """Guard A: a day with a stream that has no transcript yet (live, waiting for its download, downloaded but not
    transcribed) is no compared day: 0 minutes there must never read as a day he skipped a story."""
    from common import P, write_tsv
    cfg, _ = feat
    con = reel.public_db(cfg)
    assert set(features.stream_days(con)) == {"2026-10-20", "2026-11-01"}
    assert features.untranscribed_days(cfg, con) == set()
    fields = ["id", "source", "platform", "url", "title", "date", "duration", "is_live", "timestamp"]
    row = lambda vid, date="", live=0: {"id": vid, "source": "s", "platform": "twitch", "url": "", "title": "t",
                                         "date": date, "duration": "", "is_live": live, "timestamp": ""}
    write_tsv(P(cfg, "logs") / "inventory.tsv",
              [row("v1001", "20261101"),                     # transcribed
               row("v2002", "20261020"),                     # its YouTube copy ytABCDEFGH1 is transcribed
               row("v1005", "20261101", live=1)], fields)    # a second stream that day, still live
    waiting = features.untranscribed_days(cfg, con)
    assert waiting == {"2026-11-01"}
    assert set(features.stream_days(con, waiting)) == {"2026-10-20"}
    (P(cfg, "audio") / "v1006.info.json").write_text(json.dumps({"upload_date": "20261103"}))   # downloaded only
    write_tsv(P(cfg, "logs") / "inventory.tsv", [row("v1007")], fields)    # no date looked up yet: from Nov 1 on
    assert features.untranscribed_days(cfg, con, today=dt.date(2026, 11, 3)) == {"2026-11-01", "2026-11-02", "2026-11-03"}
    con.close()


def test_blindspot_settles_by_the_three_day_rule(feat, monkeypatch):
    """Guard B: a blindspot only once the late window has passed (today after peak + 3 days) and every stream day up
    to then is transcribed; until then 'pending' (no badge). Coverage can still reject it early."""
    cfg, st, story, days, posts, threads = _bs_setup(feat, 160)
    con = reel.public_db(cfg)
    stories = {"g1": story}
    _bs_fake(monkeypatch, "buy Greenland")
    cands = {"g1": {"days": days, "mins": {}}}
    check = lambda aired, today, waiting=frozenset(): features.check_blindspots(
        cfg, st, con, stories, cands, aired, True, {"g1": posts}, (threads, set(days)), waiting, today)["g1"]
    hit = lambda d, text: (d, "v1001", 1.0 + len(text), "Hasan", text[:200], text)
    quiet = {"g1": [hit(days[0], "Greenland is so cold, the shark there lives forever")]}
    r = check(quiet, dt.date(2026, 11, 6))                 # it peaked on Nov 5, one day ago
    assert r["status"] == "pending" and "settles on 2026-11-09" in r["reason"] and r["settles"] == "2026-11-09"
    assert check(quiet, dt.date(2026, 11, 8))["status"] == "pending"          # the late window's last day
    r = check(quiet, dt.date(2026, 11, 9), waiting={"2026-11-08"})        # a stream day in the window not transcribed
    assert r["status"] == "pending" and "2026-11-08" in r["reason"]
    assert check(quiet, dt.date(2026, 11, 9), waiting={"2026-11-09"})["status"] == "blindspot"   # after the window
    r = check(quiet, dt.date(2026, 11, 9))
    assert r["status"] == "blindspot", r["reason"]
    # covered on day 2: rejected at once, no need to wait
    covered = {"g1": [hit(days[1], f"they want to buy Greenland, take {i}") for i in range(3)]}
    r = check(covered, dt.date(2026, 11, 6))
    assert r["status"] == "rejected" and "came up on stream" in r["reason"]
    con.close()


def test_older_streams_topics_come_last_at_their_own_cap(feat):
    cfg, fake = feat
    cfg["features"]["older_topics_max_requests"] = 0
    cfg["features"]["older_topics_leftover_requests"] = 0
    features.run(cfg, {"topics"})
    st = features.settings(cfg)
    con = reel.public_db(cfg)
    reqs = features.topic_requests(st, con)
    done = {r[4]["video_id"]: reel.usable(reel.cache_get(cfg, "topics", r[0])) for r in reqs}
    assert done["v1001"] and done.get("ytABCDEFGH1") is False        # the YouTube re-upload waits (cap 0)
    cfg["features"]["older_topics_max_requests"] = 5
    features.run(cfg, {"topics"})
    assert all(reel.usable(reel.cache_get(cfg, "topics", r[0])) for r in features.topic_requests(st, con))


# ---------------------------------------------------------------- receipts first, themes across weeks (2026-11-30)
def kinds_asked(monkeypatch) -> list:
    """Every Claude call features.py makes, in order, as (kind, requests)."""
    seen, real = [], reel.run_cli

    def wrapped(cfg, st, kind, reqs):
        seen.append((kind, len(reqs)))
        return real(cfg, st, kind, reqs)
    monkeypatch.setattr(reel, "run_cli", wrapped)
    return seen


def test_receipts_go_first_and_older_topics_take_the_leftovers(feat, monkeypatch):
    cfg, fake = feat
    cfg["features"]["older_topics_max_requests"] = 0             # the older stream gets only the leftover turn
    seen = kinds_asked(monkeypatch)
    rep = features.run(cfg)
    kinds = [k for k, _ in seen]
    assert rep["stopped"] is None and "themes" not in kinds and "receipts" not in kinds   # nothing indexed before
    assert kinds[0] == "topics" and kinds.index("stories") < kinds.index("tags") < kinds.index("chatvs")
    assert kinds[-1] == "topics" and seen[-1] == ("topics", 1) and rep["topics"]["older_leftover"] == 1
    seen.clear()
    rep = features.run(cfg)
    assert [k for k, _ in seen][:3] == ["themes", "receipts", "rverify"]                  # before anything else
    assert rep["receipts"] == {"approved": 1} and rep["themes"]["themes"] == 1


def test_usage_limit_in_receipts_skips_the_later_claude_steps(feat):
    cfg, fake = feat
    features.run(cfg, {"topics", "stories"})                   # indexed by an earlier run, no receipts yet
    fake.limit_on = {features.RECEIPT_RUBRIC}
    n = len(fake.calls)
    rep = features.run(cfg)
    assert rep["stopped"] == "usage limit" and "published" in rep       # the free parts still publish
    assert [c[0] for c in fake.calls[n:]] == [features.THEME_RUBRIC[:40], features.RECEIPT_RUBRIC[:40]]


def _entry(label, vid, date, quotes, t0=0.0):
    return {"label": label, "video_id": vid, "date": date, "people": [], "kind": "news_politics", "minutes": 5,
            "positions": [{"position": f"He said: {q}", "quote": q, "t": t0 + 10.0 * i} for i, q in enumerate(quotes)]}


def _themed():
    lk = lambda label: features.label_key("stream", label)
    state = {"stories": {"s1": {"title": "Shutdown in January", "summary": "The January shutdown."},
                         "s2": {"title": "Shutdown in June", "summary": "The June shutdown."},
                         "s3": {"title": "A one-off", "summary": "Something that happened once."}},
             "assigned": {lk("Shutdown Jan"): "s1", lk("Shutdown Jun"): "s2", lk("One-off"): "s3"}}
    ts = {"themes": {"T": {"title": "Government shutdowns", "summary": "Who is to blame for shutdowns."}},
          "assigned": {"s1": "T", "s2": "T", "s3": "none"}}
    entries = [_entry("Shutdown Jan", "a1", "2026-01-05", ["jan one", "jan two"]),
               _entry("Shutdown Jan", "a2", "2026-01-20", ["jan three", "jan four"]),
               _entry("Shutdown Jun", "b1", "2026-06-10", ["jun one", "jun two", "jun three"]),
               _entry("One-off", "c1", "2026-03-01", ["once", "twice"])]
    return state, ts, entries


def test_theme_requests_hold_every_week_and_split_evenly():
    st = {**features.DEFAULTS, "model": "claude-opus-5-5"}
    state, ts, entries = _themed()
    [r] = features.theme_receipt_requests(st, state, ts, entries)
    meta = r[4]
    assert meta["theme"] == "T" and meta["stories"] == ["s1", "s2"] and meta["chunks"] == 1
    assert len(meta["positions"]) == 7 and {p["story"] for p in meta["positions"]} == {"s1", "s2"}
    assert meta["positions"][0]["date"] == "2026-01-05" and meta["positions"][-1]["date"] == "2026-06-10"
    assert "S1 = Shutdown in January" in r[2] and "S2 = Shutdown in June" in r[2] and "jun three" in r[2]
    assert r[1] == features.RECEIPT_RUBRIC and r[3] == features.RECEIPT_SCHEMA                 # the same finder
    # the January story qualifies alone too, but its theme request holds all of it: not asked twice (answers it
    # already has are still read); June alone has too few positions; the one-off has no theme
    asked, reqs = features.receipt_plan(st, state, ts, entries)
    assert [x[0] for x in asked] == [r[0]] and [x[4].get("story") for x in reqs] == [None, "s1"]
    assert features.theme_receipt_requests(st, state, ts, entries)[0][0] == r[0]              # stable cache key
    # more positions than fit: the fewest requests that do, each spread over the whole period and both stories,
    # together holding every position once; the per-story request is asked again
    st2 = {**st, "theme_max_positions": 3, "receipt_min_positions": 2}
    chunks = features.theme_receipt_requests(st2, state, ts, entries)
    assert len(chunks) == 3 and all(c[4]["chunks"] == 3 and "part " in c[2] for c in chunks)
    pids = [p["pid"] for c in chunks for p in c[4]["positions"]]
    assert sorted(pids) == sorted(p["pid"] for p in meta["positions"]) and len(set(pids)) == 7
    for c in chunks:
        dates = [p["date"] for p in c[4]["positions"]]
        assert dates[0] < "2026-02-01" and dates[-1] == "2026-06-10"
    asked, _ = features.receipt_plan(st2, state, ts, entries)
    assert [x[4].get("story") for x in asked] == [None, None, None, "s1"]
    # a theme with one story that a per-story request already shows whole adds nothing
    one = {"themes": ts["themes"], "assigned": {"s1": "T", "s2": "none", "s3": "none"}}
    assert features.theme_receipt_requests(st, state, one, entries) == []


def test_a_pair_found_by_a_story_and_its_theme_is_checked_once(feat):
    cfg, fake = feat
    OTHER = "Landlords are the ones who should decide what rent is fair here"
    SAME_DAY = "Rent caps would fix every housing problem in this city overnight"
    DECIDED = "I have never once said rent control was a good idea for anyone"
    lk = lambda label: features.label_key("stream", label)
    state = {"stories": {"s1": {"title": "Rent control fight", "summary": "Arguments over rent control."},
                         "s2": {"title": "Housing costs", "summary": "Rents in big cities."}},
             "assigned": {lk("Rent A"): "s1", lk("Housing B"): "s2"}}
    ts = {"themes": {"T": {"title": "Housing and rent policy", "summary": "What to do about rents."}},
          "assigned": {"s1": "T", "s2": "T"}}
    entries = [_entry("Rent A", "ytABCDEFGH1", "2026-10-20", [EARLY], 40), _entry("Rent A", "v1001", "2026-11-01", [LATE], 200),
               _entry("Housing B", "v1001", "2026-11-01", [SAME_DAY, OTHER, DECIDED], 300)]
    features.save_json(features.work_dir(cfg) / "stories.json", state)
    features.save_json(features.themes_path(cfg), ts)
    st = features.settings(cfg)
    asked, reqs = features.receipt_plan(st, state, ts, entries)
    [theme_req] = [r for r in reqs if r[4].get("theme")]
    [story_req] = [r for r in reqs if not r[4].get("theme")]
    assert [r[0] for r in asked] == [theme_req[0]]
    idx = lambda r, q: next(i for i, p in enumerate(r[4]["positions"]) if p["quote"] == q)
    pair = lambda r, a, b, s=4: {"a": idx(r, a), "b": idx(r, b), "kind": "reversal", "question": "Rent control?",
                                 "strength": s, "why": "opposite"}
    pos = {p["quote"]: p for p in theme_req[4]["positions"]}
    decided = reel.h("receipt", pos[EARLY]["pid"], pos[DECIDED]["pid"])[:12]
    owner = {"id": decided, "status": "rejected", "decided_by": "owner", "note": "kept as the owner left it"}
    features.save_json(features.queue_path(cfg), {decided: owner})
    # the story's answer from before themes, and the theme's: the same pair (in either order), a weak one, a
    # same-day one and one the owner already decided
    reel.cache_put(cfg, "receipts", story_req[0], {"status": "succeeded", "result": {"pairs": [pair(story_req, LATE, EARLY)]}})
    reel.cache_put(cfg, "receipts", theme_req[0], {"status": "succeeded", "result": {"pairs": [
        pair(theme_req, EARLY, LATE), pair(theme_req, EARLY, OTHER, 2), pair(theme_req, LATE, SAME_DAY),
        pair(theme_req, EARLY, DECIDED)]}})
    con = reel.public_db(cfg)
    try:
        assert features.run_receipts(cfg, st, con, entries) is None
    finally:
        con.close()
    assert [c[0] for c in fake.calls] == [features.RVERIFY_RUBRIC[:40]]          # one check, for the one pair
    q = features.load_json(features.queue_path(cfg), {})
    assert q[decided] == owner and len(q) == 2
    [r] = [v for k, v in q.items() if k != decided]
    assert r["id"] == reel.h("receipt", pos[EARLY]["pid"], pos[LATE]["pid"])[:12]
    assert r["status"] == "approved" and r["theme"] == "T" and r["story"] == "s1" and r["a"]["quote"] == EARLY
    features.publish_receipts(cfg)
    [pub] = published(cfg, "receipts")["receipts"]
    assert pub["id"] == r["id"] and "theme" not in pub and pub["story_title"] == "Rent control fight"


def test_blindspot_why_track_record_and_checked_note(feat, monkeypatch):
    """Owner, 2026-12-09: each blindspot says why it stands out, from his own past coverage. The track record is data
    (same theme or keyword = related; same kind of event with the other bloc acting = mirror; 3+ minutes only); the
    note is written by Claude and shown only once a second check approves or corrects it."""
    cfg, _ = feat
    st = features.settings(cfg)
    features.save_json(features.themes_path(cfg), {"themes": {"t1": {"title": "Democratic establishment", "summary": "x"}},
                                                   "assigned": {"b": "t1", "r1": "t1"}})
    pos = lambda q: [{"position": "He criticises Newsom.", "quote": q, "date": "2026-10-02", "video_id": "v1001", "t": 50.0}]
    S = lambda sid, title, m, tags=None: {"id": sid, "title": title, "hasan_minutes": m, "first": "2026-10-01",
                                          "last": "2026-10-03", "tags": tags}
    war = lambda bloc: {"world_event": True, "event_type": "war_or_invasion", "actor": "x", "actor_bloc": bloc, "target": "y"}
    by_id = {"b": S("b", "Newsom commutes death sentences", 0, war("us_and_allies")),
             "r1": S("r1", "Prop 50 campaign", 40), "r2": S("r2", "Newsom podcast", 12), "r3": S("r3", "Newsom tweet", 2),
             "m1": S("m1", "Russia strikes Kyiv", 25, war("not_us_allied")), "m2": S("m2", "Israel strikes", 30, war("us_and_allies")),
             "x": S("x", "GTA VI trailer", 90)}
    kw = {"b": ["Newsom commutes", "death row", "President Trump"], "r2": ["Newsom v. Trump"], "r3": ["Newsom tweet"],
          "x": ["Trump GTA"]}                    # Trump and President are too common to link stories
    details = {k: {"title": v["title"], "summary": "s", "keywords": kw.get(k, ["other"]),
                   "all_positions": pos("Newsom is a ghoul") if k == "r1" else []} for k, v in by_id.items()}
    assert features.why_names(kw["b"]) == {"newsom"}
    rec = features.track_record(st, "b", by_id, details, features.themes_state(cfg)["assigned"])
    # a shared name first, then the same theme; the 2-minute story and the game are left out
    assert [(r["id"], r["kind"]) for r in rec] == [("r2", "related"), ("r1", "related"), ("m1", "mirror")]
    assert rec[0]["shared"] == ["newsom"] and rec[1]["said"][0]["quote"] == "Newsom is a ghoul"
    # elections are not mirrored: the same kind of event only counts where someone acts on someone else
    by_id["b"]["tags"] = dict(war("us_and_allies"), event_type="elections_and_democracy")
    by_id["m1"]["tags"] = dict(war("not_us_allied"), event_type="elections_and_democracy")
    assert [r["id"] for r in features.track_record(st, "b", by_id, details, {})] == ["r2"]
    by_id["b"]["tags"], by_id["m1"]["tags"] = war("us_and_allies"), war("not_us_allied")

    verdict = {"ok": False, "problems": "minutes wrong", "stake": "good_for_critics_targets",
               "side": "establishment Democrats such as Gavin Newsom", "text": "He spent 40 min on Prop 50 (Oct 1-3)."}
    calls = []

    def run(args, input=None, **kw):
        system = args[args.index("--system-prompt") + 1]
        calls.append(system[:20])
        if system == features.WHY_RUBRIC:
            assert "#1 [related] Prop 50 campaign | 40 min" in input and "Newsom is a ghoul" in input
            assert "#0 [related] Newsom podcast | 12 min | 2026-10-01 to 2026-10-03 | shares the name: newsom" in input
            body = {"stake": "good_for_critics_targets", "side": "Newsom", "text": "He spent 400 min on Prop 50.", "cites": [1, 7, "x"]}
        elif system == features.WHYCK_RUBRIC:
            body = verdict
        else:
            raise AssertionError(system[:60])
        out = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(body),
               "structured_output": body, "stop_reason": "end_turn"}
        return NS(returncode=0, stdout=json.dumps(out) + "\n", stderr="")
    monkeypatch.setattr("subprocess.run", run)
    w = features.blindspot_why(cfg, st, ["b"], by_id, details)["b"]
    assert w["text"] == "He spent 40 min on Prop 50 (Oct 1-3)." and w["checked"] == "corrected"
    assert w["stake"] == "good_for_critics_targets" and w["cites"] == [1] and len(calls) == 2
    features.blindspot_why(cfg, st, ["b"], by_id, details)       # cached: asks nothing
    assert len(calls) == 2
    assert features.why_status({"status": "late", "peak": "2026-10-14", "late": {"days_after_peak": 5, "first": "2026-10-19"}}) \
        .startswith("Status: covered late") and "5 days after" in features.why_status(
            {"status": "late", "peak": "2026-10-14", "late": {"days_after_peak": 5, "first": "2026-10-19"}})
    assert features.why_status(None).startswith("Status: blindspot")
    # the check rejects it and gives no fixed text: the card shows the track record only
    verdict = {"ok": False, "problems": "motive claim", "stake": "none", "side": "", "text": ""}
    details["b"]["summary"] = "s2"                               # new evidence: asked again
    w = features.blindspot_why(cfg, st, ["b"], by_id, details)["b"]
    assert w["text"] == "" and w["stake"] is None and len(w["record"]) == 3
    # no Claude allowed (usage limit night): track record only, nothing asked
    details["b"]["summary"] = "s3"
    n = len(calls)
    w = features.blindspot_why(cfg, st, ["b"], by_id, details, run_claude=False)["b"]
    assert w["text"] == "" and len(calls) == n
