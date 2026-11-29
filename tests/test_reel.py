import datetime as dt
import json
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import reel

WEEK = "2026-11-01"          # Sunday; the fixture's v1001 is dated 2026-11-01


class FakeBatches:
    """Answers like Claude would, by rule. Screen: flags the rent-control line (plus one invented quote).
    Judge: keeps it, with one real and one invented chat example."""
    def __init__(self, refuse=False):
        self.created, self.refuse, self.store = [], refuse, {}

    def create(self, requests):
        bid = f"b{len(self.created)}"
        self.created.append(requests)
        self.store[bid] = requests
        return NS(id=bid)

    def retrieve(self, bid):
        return NS(processing_status="ended")

    def results(self, bid):
        for r in self.store[bid]:
            user = r["params"]["messages"][0]["content"]
            if r["custom_id"].startswith("f"):
                yield self.fact(r)
                continue
            if r["custom_id"].startswith("c"):        # chat check: flags the message about rent, by its id
                flags = [{"id": int(line.split("\t")[0]), "category": "harassment_or_doxxing", "why": "test"}
                         for line in user.splitlines() if "\t" in line and "too damn high" in line]
                flags.append({"id": 999999999, "category": "slur", "why": "an id that is not in the list"})
                body = {"flags": flags}
            elif r["custom_id"].startswith("s"):
                moments = []
                if "rent control" in user:
                    moments.append({"start": 6.5, "end": 12, "stance": "own_view", "category": "other",
                                    "severity": 6, "quote": "the housing market and rent control", "why": "test"})
                    moments.append({"start": 300, "end": 310, "stance": "own_view", "category": "other",
                                    "severity": 9, "quote": "words that were never said", "why": "invented"})
                claims = []
                if "rent control" in user:
                    claims = [{"start": 6.5, "quote": "the housing market and rent control", "topic": "economy",
                               "claim": "Rent control is today's topic", "importance": 4},
                              {"start": 1, "quote": "Welcome back everybody", "topic": "other",
                               "claim": "He welcomed viewers back", "importance": 3},
                              {"start": 300, "quote": "Okay chat that was the glacier video", "topic": "science_and_health",
                               "claim": "Glaciers are retreating", "importance": 5},
                              {"start": 2, "quote": "never said this", "topic": "other", "claim": "x", "importance": 5},
                              {"start": 5, "quote": "Welcome back", "topic": "other", "claim": "dup", "importance": 1}]
                body = {"moments": moments, "claims": claims}
            else:
                body = {"keep": True, "stance": "own_view", "severity": 7, "confidence": "high",
                        "categories": ["misinformation"], "title": "Rent control segment", "summary": "s",
                        "why_notable": "w", "nuance": "n", "chat_reaction": "c",
                        "chat_examples": ["rent is too damn high https://example.com/x", "a message nobody sent"],
                        "quote": "housing market and rent control", "clip_start": 0, "clip_end": 9999,
                        "segment_reason": "the whole opening"}
            stop = "refusal" if self.refuse and r["custom_id"].startswith("j") else "end_turn"
            msg = NS(stop_reason=stop, content=[NS(type="text", text=json.dumps(body))],
                     usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0))
            yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=msg))


    def fact(self, r):
        user = r["params"]["messages"][0]["content"]
        assert r["params"]["tools"][0]["type"] == "web_search_20260209" and "format" not in r["params"]["output_config"]
        found = [NS(type="web_search_result", url="https://example.org/real", title="Real")]
        if "Glaciers" in user:      # a false verdict citing only a source the search never returned: must be dropped
            body = {"verdict": "false", "claim": "c", "correction": "x", "explanation": "e", "confidence": "high",
                    "sources": [{"url": "https://invented.example/none", "title": "made up"}]}
        elif "welcomed" in user:
            body = {"verdict": "not_checkable", "claim": "c", "correction": "", "explanation": "greeting",
                    "confidence": "high", "sources": []}
        else:
            body = {"verdict": "misleading", "claim": "Rent control is the topic", "correction": "Partly.",
                    "explanation": "Checked.", "confidence": "medium",
                    "sources": [{"url": "https://example.org/real", "title": "Real"},
                                {"url": "https://invented.example/x", "title": "not searched"}]}
        content = [NS(type="server_tool_use"), NS(type="web_search_tool_result", content=found),
                   NS(type="text", text="I searched. Here is my verdict:\n" + json.dumps(body))]
        msg = NS(stop_reason="end_turn", content=content,
                 usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0))
        return NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=msg))


class FakeClient:
    def __init__(self, **kw):
        self.messages = NS(batches=FakeBatches(**kw))


@pytest.fixture()
def reel_project(project, tmp_path):
    import shutil
    from common import load_config
    root, _ = project
    alt = tmp_path / "proj"
    shutil.copytree(root, alt)
    cfg = load_config(alt / "config.yaml")
    cfg["reel"] = {**(cfg.get("reel") or {}), "backend": "api"}      # these tests drive the batch API path
    return alt, cfg


def test_last_finished_week():
    sunday = dt.datetime(2026, 11, 22, 9)          # a Sunday: last week is Nov 15-21
    assert reel.last_finished_week(sunday) == "2026-11-15"
    assert reel.last_finished_week(dt.datetime(2026, 11, 21, 23)) == "2026-11-08"   # Saturday: week not over
    assert reel.last_finished_week(dt.datetime(2026, 11, 17, 12)) == "2026-11-08"
    with pytest.raises(SystemExit):
        reel.week_bounds("2026-11-02")             # a Monday


def test_build_estimates_then_screens_judges_and_writes(reel_project):
    root, cfg = reel_project
    assert reel.build(cfg, WEEK, yes=False) == "estimate"
    client = FakeClient()
    assert reel.build(cfg, WEEK, client=client, yes=True) == "waiting"          # screen batch submitted
    assert len(client.messages.batches.created) == 1
    assert reel.build(cfg, WEEK, client=client, yes=True) == "waiting"          # collected; judge + fact batches
    assert len(client.messages.batches.created) == 3
    judge_reqs = client.messages.batches.created[1]
    fact_reqs = client.messages.batches.created[2]
    assert len(fact_reqs) == 3        # invented quote dropped, near-duplicate merged
    assert len(judge_reqs) == 1                                                  # invented-quote moment dropped
    assert "rent is too damn high" in judge_reqs[0]["params"]["messages"][0]["content"]   # chat went to Claude
    assert reel.build(cfg, WEEK, client=client, yes=True) == "waiting"          # clip chosen; chat-check batch
    assert len(client.messages.batches.created) == 4
    assert all(r["custom_id"].startswith("c") for r in client.messages.batches.created[3])
    assert reel.build(cfg, WEEK, client=client, yes=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert out["week_end"] == "2026-11-07" and [s["video_id"] for s in out["streams"]] == ["v1001"]
    [c] = out["clips"]
    assert c["video_id"] == "v1001" and c["severity"] == 7 and c["embed_type"] == "twitch"
    assert c["chat_examples"] == ["rent is too damn high https://example.com/x"]  # invented chat line dropped
    [flag] = c["chat_flags"]                       # the flagged message, by id; the invented id is dropped
    assert flag["category"] == "harassment_or_doxxing" and isinstance(flag["id"], int)
    assert c["start"] >= 0 and c["end"] - c["start"] <= 900                       # long segment kept, capped at 15 min
    assert c["end"] - c["start"] > 150 and c["segment_reason"] == "the whole opening"
    [f] = out["fact_checks"]                       # not_checkable and the unsourced 'false' are not published
    assert f["verdict"] == "misleading" and f["topic"] == "economy" and f["t"] == 6.5
    assert [x["url"] for x in f["sources"]] == ["https://example.org/real"]       # unsearched URL dropped
    assert out["fact_summary"]["checked"] == 1 and out["fact_summary"]["by_verdict"]["misleading"] == 1
    assert any("rent control" in l["text"] for l in c["lines"])
    # nothing changed: rebuilding uses the cache, no new batches
    assert reel.build(cfg, WEEK, client=client, yes=True) == "written"
    assert len(client.messages.batches.created) == 4


def test_build_wait_runs_through_and_refusals_are_skipped(reel_project):
    root, cfg = reel_project
    client = FakeClient(refuse=True)
    assert reel.build(cfg, WEEK, client=client, yes=True, wait=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert out["clips"] == [] and out["candidates_judged"] == 1
    # a refused moment is cached as a failure, so the next run doesn't resubmit it
    assert reel.build(cfg, WEEK, client=client, yes=True) == "written"
    assert len(client.messages.batches.created) == 3


def test_build_respects_budget_and_empty_weeks(reel_project):
    root, cfg = reel_project
    assert reel.build(cfg, WEEK, client=FakeClient(), yes=True, budget=0.0) == "over_budget"
    assert reel.build(cfg, "2026-11-15", client=FakeClient(), yes=True) == "empty"


def test_auto_waits_for_sunday_then_refreshes_only_on_change(reel_project):
    root, cfg = reel_project
    client = FakeClient()
    saturday = dt.datetime(2026, 11, 7, 23)        # week Nov 1-7 not over; Oct 25-31 has no streams
    assert reel.auto(cfg, client=client, now=saturday) == "up_to_date"
    early_sunday = dt.datetime(2026, 11, 8, 7)     # before build_after_hour (10): last week's reel stands
    assert reel.auto(cfg, client=client, now=early_sunday) == "up_to_date"
    assert client.messages.batches.created == []
    sunday = dt.datetime(2026, 11, 8, 11)
    results = [reel.auto(cfg, client=client, now=sunday) for _ in range(5)]
    assert results == ["2026-11-01: waiting"] * 3 + ["2026-11-01: written", "up_to_date"]   # screen, judge+fact, chat
    assert (root / "reels" / f"{WEEK}.json").exists()


def test_auto_backfills_earlier_weeks_within_limits(reel_project):
    root, cfg = reel_project
    assert reel.backfill_weeks(reel.settings(cfg), "2026-11-01") == []          # off unless backfill_from is set
    st = {**reel.settings(cfg), "backfill_from": "2026-10-15", "max_backfill_weeks": 12}
    assert reel.backfill_weeks(st, "2026-11-01") == ["2026-10-25", "2026-10-18", "2026-10-11"]   # rounded to Sunday
    assert reel.backfill_weeks({**st, "max_backfill_weeks": 1}, "2026-11-01") == ["2026-10-25"]
    cfg["reel"] = {**(cfg.get("reel") or {}), "backfill_from": "2026-10-11"}
    client, sunday = FakeClient(), dt.datetime(2026, 11, 8, 11)
    results = [reel.auto(cfg, client=client, now=sunday) for _ in range(10)]
    assert results[3] == "2026-11-01: written"                                   # the latest week first
    assert "2026-10-18: written" in results and results[-1] == "up_to_date"     # then the week with ytABCDEFGH1
    assert not (root / "reels" / "2026-10-25.json").exists()                    # no streams: nothing built


def test_reel_api(reel_project):
    root, cfg = reel_project
    reel.build(cfg, WEEK, client=FakeClient(), yes=True, wait=True)
    from webcore import create_app
    c = TestClient(create_app(cfg, "public"))
    weeks = c.get("/api/reels").json()["weeks"]
    assert weeks == [{"week": WEEK, "week_end": "2026-11-07", "clips": 1, "streams": 1,
                      "generated_at": weeks[0]["generated_at"]}]
    r = c.get(f"/api/reels/{WEEK}").json()
    assert r["clips"][0]["title"] == "Rent control segment"
    for bad in ("2026-11-02", "..%2fconfig.yaml", "%2e%2e%2f..%2fconfig", "nope"):
        assert c.get(f"/api/reels/{bad}").status_code == 404
    assert c.get("/reel.html").status_code == 200
    fc = c.get("/api/factchecks").json()
    assert fc["total"]["misleading"] == 1 and fc["by_topic"]["economy"]["misleading"] == 1
    assert fc["weeks"] == [{"week": WEEK, "false": 0, "misleading": 1, "unsupported": 0, "mostly_accurate": 0,
                            "accurate": 0}]


def test_last_json():
    assert reel.last_json('text {"a": 1} more {"b": {"c": 2}}') == {"b": {"c": 2}}
    assert reel.last_json('{"a": "brace } inside"}') == {"a": "brace } inside"}
    assert reel.last_json("no json here") is None


def test_quote_matching_ignores_punctuation_but_not_words():
    text = reel.norm("Welcome back, everybody! Today we're talking about the housing market — and rent control.")
    assert reel.quoted("welcome back everybody", text)
    assert reel.quoted("Today we’re talking about the housing market and rent control", text)   # curly ', no dash
    assert reel.quoted('"the housing market, and rent control."', text)
    assert not reel.quoted("the housing market and rent strikes", text)
    assert not reel.quoted("", text) and not reel.quoted("...", text)
    assert not reel.quoted("rent", reel.norm("current events"))          # whole words only


def test_diagnostics_and_rebuild_on_new_version(reel_project):
    root, cfg = reel_project
    client = FakeClient()
    reel.build(cfg, WEEK, client=client, yes=True, wait=True)
    path = root / "reels" / f"{WEEK}.json"
    out = json.loads(path.read_text())
    d = out["diagnostics"]
    assert out["version"] == reel.VERSION
    assert d["screen_windows"] == 1 and d["screen_status"] == {"succeeded": 1}
    assert d["moments"] == 2 and d["moments_quote_mismatch"] == 1 and d["examples_quote_mismatch"] == ["words that were never said"]
    assert d["claims"] == 5 and d["claims_low_importance"] == 1 and d["claims_quote_mismatch"] == 1
    assert d["judged_kept"] == 1 and d["fact_not_checkable"] == 1 and d["fact_no_found_source"] == 1
    # a reel made by older code is rebuilt by auto, from cache: no new batches
    out["version"] = 2
    path.write_text(json.dumps(out))
    n = len(client.messages.batches.created)
    assert reel.auto(cfg, client=client, now=dt.datetime(2026, 11, 8, 11)) == "2026-11-01: written"
    assert len(client.messages.batches.created) == n
    assert reel.auto(cfg, client=client, now=dt.datetime(2026, 11, 8, 12)) == "up_to_date"


def test_failed_answers_are_retried_once(reel_project):
    root, cfg = reel_project

    class Flaky(FakeBatches):
        def results(self, bid):
            for r in self.store[bid]:
                yield NS(custom_id=r["custom_id"], result=NS(type="errored"))
    c = FakeClient(); c.messages.batches = Flaky()
    assert reel.build(cfg, WEEK, client=c, yes=True) == "waiting"     # submitted
    assert reel.build(cfg, WEEK, client=c, yes=True) == "waiting"     # errored -> resubmitted once
    assert reel.build(cfg, WEEK, client=c, yes=True) == "written"     # errored again: give up, write what there is
    assert len(c.messages.batches.created) == 2
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert out["diagnostics"]["screen_status"] == {"errored": 1}


def test_chat_metrics():
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row          # as public_db() opens it
    con.execute("CREATE TABLE chat(video_id TEXT, t REAL, author TEXT, text TEXT, first_msg INTEGER, kind TEXT, deleted INTEGER)")
    rows = [("v", 1000 - 300 + i * 30, f"a{i}", "just chatting about stuff", 0) for i in range(10)]     # 2/min before
    said = ["landlords are parasites", "parasites lol", "true landlords suck", "so true about landlords", "based"]
    rows += [("v", 1000 + i, f"b{i}", f"{said[i % 5]} {'!' * (i // 5)} {i}", 1 if i < 5 else 0) for i in range(20)]
    rows += [("v", 1030 + i, f"c{i}", "LANDLORDS OUT NOW!!", 0) for i in range(6)]                    # 6 accounts in 6 s
    rows += [("v", 1100 + i, f"d{i}", "four accounts only here", 0) for i in range(4)]                # below the burst bar
    rows += [("v", 1100 + i * 100, f"e{i}", "same words but slowly", 0) for i in range(6)]            # too spread out
    rows += [("v", 1200 + i, f"f{i}", "KEKW", 0) for i in range(8)]                                   # emote spam: ignored
    con.executemany("INSERT INTO chat VALUES(?,?,?,?,?,'msg',0)", rows)
    lines = [{"t": 1000, "speaker": "Hasan", "text": "Landlords are parasites, all of them."},
             {"t": 1010, "speaker": "Media", "text": "parasites documentary"}]
    m = reel.chat_metrics(con, "v", 1000, 1060, "Landlords are parasites", lines)
    assert m["rate_before"] == 2.0 and m["rate_during"] > 20
    assert m["echo_share"] > 0.4 and m["echo_share_before"] == 0.0
    assert m["bursts"] == 1 and m["burst_accounts"] == 6 and m["burst_examples"][0]["text"] == "LANDLORDS OUT NOW!!"
    assert m["first_msg_share"] > m["first_msg_share_stream"] * 0.9


def test_burst_key_ignores_emotes_and_mentions():
    assert reel.burst_key("KEKW @alice lol") == ""
    assert reel.burst_key("hasL hasRaid OMEGALUL KEKW") == ""
    assert reel.burst_key("@bob free palestine now hasL") == "free palestine now"
    assert reel.burst_key("LANDLORDS OUT NOW!!") == "landlords out now"


# ---------------------------------------------------------------- subscription backend (claude -p)
class FakeClaude:
    """Stands in for `claude -p --output-format stream-json`: answers each call as FakeBatches would, records the
    arguments and environment, and can run out of usage after a number of calls."""
    def __init__(self, limit_after=None):
        self.calls, self.limit_after, self.batches = [], limit_after, FakeBatches()

    def __call__(self, args, input=None, env=None, **kw):
        self.calls.append((args, env))
        if self.limit_after is not None and len(self.calls) > self.limit_after:
            ev = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "result": "Claude AI usage limit reached", "api_error_status": 429}
            return NS(returncode=1, stdout=json.dumps(ev) + "\n", stderr="")
        tools = args[args.index("--tools") + 1]
        schema = json.loads(args[args.index("--json-schema") + 1]) if "--json-schema" in args else None
        props = (schema or {}).get("properties", {})
        kind = "f" if tools == "WebSearch" else "s" if "moments" in props else "c" if "flags" in props else "j"
        req = {"custom_id": f"{kind}0-x", "params": {"messages": [{"role": "user", "content": input}],
                                                    "tools": [{"type": "web_search_20260209"}], "output_config": {}}}
        res = next(iter(self.batches.results_for([req])))
        msg = res.result.message
        text = "".join(b.text for b in msg.content if b.type == "text")
        lines = []
        if kind == "f":     # the search's tool result, as Claude Code's stream shows it
            lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "content":
                          "Links: [{\"title\":\"Real\",\"url\":\"https://example.org/real\"}]"}]}})
        final = {"type": "result", "subtype": "success", "is_error": False, "result": text,
                 "stop_reason": "end_turn", "total_cost_usd": 0.01}
        if schema is not None:
            final["structured_output"] = json.loads(text)
        lines.append(final)
        return NS(returncode=0, stdout="\n".join(json.dumps(x) for x in lines) + "\n", stderr="")


def _results_for(self, reqs):
    self.store["tmp"] = reqs
    return self.results("tmp")


FakeBatches.results_for = _results_for


@pytest.fixture()
def sub_project(reel_project, monkeypatch):
    root, cfg = reel_project
    cfg["reel"] = {**cfg["reel"], "backend": "subscription", "cli_workers": 1}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-reach-claude")
    monkeypatch.setattr(reel, "api_client", lambda: (_ for _ in ()).throw(AssertionError("paid API used")))
    return root, cfg


def test_schemas_have_no_integer_limits():
    # structured outputs refuse "minimum"/"maximum" on integers; every request of Nov 22, 2026 errored on them
    assert "minimum" not in json.dumps([reel.SCREEN_SCHEMA, reel.JUDGE_SCHEMA, reel.CHAT_SCHEMA])
    assert "maximum" not in json.dumps([reel.SCREEN_SCHEMA, reel.JUDGE_SCHEMA, reel.CHAT_SCHEMA])
    v = reel.tidy({"status": "succeeded", "result": {"moments": [{"severity": 14}], "claims": [{"importance": 0}]}})
    assert v["result"]["moments"][0]["severity"] == 10 and v["result"]["claims"][0]["importance"] == 1


def test_subscription_builds_through_claude_p_without_the_api(sub_project, monkeypatch):
    root, cfg = sub_project
    fake = FakeClaude()
    monkeypatch.setattr("subprocess.run", fake)
    assert reel.auto(cfg, now=dt.datetime(2026, 11, 8, 12)) == "subscription backend: built by reel.py weekly"
    assert fake.calls == []                                   # the hourly run never calls Claude
    assert reel.build(cfg, WEEK, yes=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert [c["title"] for c in out["clips"]] == ["Rent control segment"]
    assert len(out["clips"][0]["chat_flags"]) == 1                # chat check ran through claude -p too
    assert [f["verdict"] for f in out["fact_checks"]] == ["misleading"]
    assert [s["url"] for s in out["fact_checks"][0]["sources"]] == ["https://example.org/real"]   # only searched URLs
    for args, env in fake.calls:
        assert "ANTHROPIC_API_KEY" not in env and "--bare" not in args and args[1] == "-p"
    assert all("--json-schema" in a for a, _ in fake.calls if a[a.index("--tools") + 1] == "")


def test_subscription_stops_at_the_usage_limit_and_resumes(sub_project, monkeypatch):
    root, cfg = sub_project
    monkeypatch.setattr("subprocess.run", FakeClaude(limit_after=0))
    assert reel.build(cfg, WEEK, yes=True) == "limit"
    assert not (root / "reels" / f"{WEEK}.json").exists()
    assert not list((reel.root(cfg) / "screen").glob("*.json"))     # a limit is not cached as a failure
    fake = FakeClaude()
    monkeypatch.setattr("subprocess.run", fake)
    # the shared Claude state (claude_gate.py) holds every Claude step off until the retry time: no call, no retry storm
    assert reel.build(cfg, WEEK, yes=True) == "limit" and fake.calls == []
    import claude_gate
    st = claude_gate.read()
    assert st["available"] is False and st["kind"] == "usage limit" and st["source"] == "reel.py screen"
    # an hour later one step is let through; its success clears the state and the week is written from the cache
    monkeypatch.setattr(claude_gate.time, "time", lambda: dt.datetime.fromisoformat(st["next_try"]).timestamp() + 1)
    assert reel.weekly(cfg, now=dt.datetime(2026, 11, 8, 12))[0] == f"{WEEK}: written"
    assert claude_gate.read()["available"] is True and claude_gate.read()["last_outage"]["kind"] == "usage limit"


def test_latest_first_does_the_newest_day_first_and_writes_the_same_week(sub_project, monkeypatch):
    root, cfg = sub_project
    monkeypatch.setattr("subprocess.run", FakeClaude())
    assert reel.build(cfg, WEEK, yes=True, latest_first=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert [c["title"] for c in out["clips"]] == ["Rent control segment"]
    assert [f["verdict"] for f in out["fact_checks"]] == ["misleading"]
    fake = FakeClaude()                       # everything is cached now: a second run sends nothing
    monkeypatch.setattr("subprocess.run", fake)
    assert reel.build(cfg, WEEK, yes=True, latest_first=True) == "written"
    assert fake.calls == []


# ---------------------------------------------------------------- VERSION 10: wrong on camera, outside signals
def _fact(**kw):
    f = {"id": "f-v1-100", "video_id": "v1", "date": "20261125", "t": 100.0, "quote": "zero israelis died",
         "claim": "Zero Israelis died", "verdict": "false", "correction": "Dozens died.", "explanation": "Checked.",
         "sources": [{"url": "https://example.org/a", "title": "A"}], "topic": "war_and_foreign_policy",
         "importance": 4, "confidence": "high"}
    return {**f, **kw}


def _video(**kw):
    return {"id": "v1", "title": "Stream", "upload_date": "20261125", "embed_type": "twitch", "embed_id": "v1",
            "source_url": "https://www.twitch.tv/videos/1", **kw}


def test_wrong_card_window_from_turns_cap_and_deleted_vod():
    st = reel.settings({})
    now = dt.datetime(2026, 11, 29, 12)
    turns = [{"start": 80.0, "end": 99.0, "speaker": "Hasan", "text": "so here is the thing"},
             {"start": 100.0, "end": 112.0, "speaker": "Hasan", "text": "In the war zero Israelis died, none."},
             {"start": 112.5, "end": 130.0, "speaker": "Media", "text": "a clip plays"}]
    c = reel.wrong_card(st, _video(), _fact(), turns, now)
    assert c["kind"] == "wrong" and c["fact_id"] == "f-v1-100" and c["id"] == "w-v1-100"
    assert c["start"] == 92.0                                  # 8 s of lead-in before his words
    assert c["end"] == 113.5                                   # through the end of the line that holds them
    assert c["verdict"] == "false" and c["correction"] == "Dozens died." and c["sources"][0]["title"] == "A"
    assert [l["t"] for l in c["lines"]] == [100.0, 112.5]     # the transcript shown beside it
    assert c["vod_gone"] is False
    # a diarized turn that runs on for minutes: capped at 90 s
    long = [{"start": 100.0, "end": 400.0, "speaker": "Hasan", "text": "zero Israelis died and then a long rant"}]
    c = reel.wrong_card(st, _video(), _fact(), long, now)
    assert c["start"] == 92.0 and c["end"] - c["start"] == 90
    # a short line still gets a watchable clip; a claim at the very start doesn't go below 0
    short = [{"start": 3.0, "end": 4.0, "speaker": "Hasan", "text": "zero Israelis died"}]
    c = reel.wrong_card(st, _video(), _fact(t=3.0), short, now)
    assert c["start"] == 0 and c["end"] == 12
    # no line holds the quote: the line at the timestamp is used
    c = reel.wrong_card(st, _video(), _fact(quote="words not in any line"), turns, now)
    assert c["end"] == 113.5
    # Twitch deletes VODs ~60 days on: the card plays on the clock; YouTube and recent Twitch VODs embed
    assert reel.wrong_card(st, _video(upload_date="20260901"), _fact(), turns, now)["vod_gone"] is True
    assert reel.wrong_card(st, _video(upload_date="20260901", embed_type="youtube"), _fact(), turns, now)["vod_gone"] is False


def test_wrong_cards_pick_false_and_misleading_of_importance_3_up(monkeypatch):
    st = reel.settings({})
    turns = [{"start": t, "end": t + 5, "speaker": "Hasan", "text": "zero israelis died"} for t in (100.0, 500.0, 900.0)]
    monkeypatch.setattr(reel, "turns_of", lambda con, vid: turns)
    facts = [_fact(id="f-v1-900", t=900.0, verdict="misleading"), _fact(), _fact(id="f-v1-105", t=105.0),
             _fact(id="f-v1-500", t=500.0, importance=2), _fact(id="f-v1-600", t=600.0, verdict="accurate"),
             _fact(id="f-v9-1", video_id="v9")]
    cards = reel.wrong_cards(st, None, [_video()], facts, dt.datetime(2026, 11, 29))
    # the same words checked twice share one card; low importance, accurate and other weeks' streams are left out
    assert [c["fact_id"] for c in cards] == ["f-v1-100", "f-v1-900"]


def test_build_writes_wrong_on_camera_cards(sub_project, monkeypatch):
    root, cfg = sub_project
    monkeypatch.setattr("subprocess.run", FakeClaude())
    assert reel.build(cfg, WEEK, yes=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    [w] = out["wrong"]                         # the misleading check of importance 4, as a clip
    [f] = out["fact_checks"]
    assert w["fact_id"] == f["id"] and w["verdict"] == "misleading" and w["start"] == 0 and w["end"] > w["t"]
    assert any("rent control" in l["text"] for l in w["lines"]) and out["version"] == reel.VERSION


def test_lsf_posts_match_and_boost(tmp_path):
    import zipfile
    st = reel.settings({})
    d = tmp_path / "reddit" / "nov24" / "2026-11-24_to_2026-11-30"
    d.mkdir(parents=True)
    at = lambda *a: dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()
    posts = [
        {"id": "a", "title": "Hasan says Kaya was never wearing a collar u/someone", "url": "https://v.redd.it/x",
         "created_utc": at(2026, 11, 26, 3), "num_comments": 900, "author": "someone",
         "permalink": "/r/LivestreamFail/comments/a/x/"},
        {"id": "b", "title": "Mehdi Hasan on the news", "url": "https://v.redd.it/y", "created_utc": at(2026, 11, 26, 3),
         "num_comments": 5, "author": "x"},
        {"id": "c", "title": "Clip", "url": "https://www.twitch.tv/videos/2?t=1h2m3s", "num_comments": 10,
         "created_utc": at(2026, 11, 26, 3), "author": "y"},
        {"id": "d", "title": "xQc reacts to Hasan", "url": "https://v.redd.it/z", "num_comments": 50,
         "created_utc": at(2026, 12, 20), "author": "z"}]
    with zipfile.ZipFile(d / "r_LivestreamFail_posts_2026-11-24_to_2026-11-30.zip", "w") as z:
        z.writestr("posts.jsonl", "\n".join(json.dumps(p) for p in posts) + "\nnot json\n")
    cfg = {"features": {"reddit_dir": str(tmp_path / "reddit")}}
    got = reel.lsf_posts(cfg, "2026-11-22")
    # posts about him in the week (not Mehdi Hasan, not a later post); no usernames kept, even inside a title
    assert [p["id"] for p in got] == ["a"]
    assert "someone" not in json.dumps(got) and "author" not in got[0] and got[0]["day"] == "2026-11-25"
    assert got[0]["permalink"] == "https://www.reddit.com/r/LivestreamFail/comments/a/x/"

    streams = [_video(id="v1", upload_date="20261125"), _video(id="v2", upload_date="20261125", embed_id="v2")]
    filler = [{"start": float(t), "end": t + 5.0, "speaker": "Hasan", "text": f"talking about the economy {t}"}
              for t in range(0, 3000, 30)]
    hit = [{"start": 1210.0, "end": 1220.0, "speaker": "Hasan", "text": "Kaya was never wearing a collar, ok?"}]
    turns_by = {"v1": sorted(filler + hit, key=lambda t: t["start"]), "v2": filler}
    m = reel.match_post(got[0], streams, turns_by)
    assert m["vid"] == "v1" and 1020 <= m["t"] <= 1210 and "kaya" in m["how"] and "collar" in m["how"]
    # a timestamped VOD link wins over the title
    m = reel.match_post({"title": "Clip", "url": "https://www.twitch.tv/videos/2?t=1h2m3s", "day": "2026-11-25"},
                        streams, turns_by)
    assert m == {"vid": "v2", "t": 3723.0, "how": "the timestamp in its link"}
    # vague titles (common words only, or words that turn up all over) are not matched
    assert reel.match_post({"title": "Hasan talking about the economy", "url": "", "day": "2026-11-25"},
                           streams, turns_by) is None
    # wrong day: not matched
    assert reel.match_post({**got[0], "day": "2026-11-28"}, streams, turns_by) is None

    # the boost: a matched post lifts a severity-4 moment above a quiet severity-5 one; an uncovered post and a
    # chat spike become candidates of their own, capped per week
    sig = [{"kind": "lsf", "vid": "v1", "t": 1200.0, "title": got[0]["title"], "comments": 900, "how": "title words",
            "permalink": "", "weight": 901},
           {"kind": "lsf", "vid": "v2", "t": 50.0, "title": "Other", "comments": 3, "how": "title words",
            "permalink": "", "weight": 4},
           {"kind": "chat", "vid": "v2", "t": 2400.0, "msgs": 300, "pushback": 40, "share": 0.13, "base": 0.01,
            "weight": 13}]
    ok = {"status": "succeeded"}
    win = lambda text: [{"start": 0.0, "end": 3000.0, "speaker": "Hasan", "text": text}]
    screened = [(streams[0], win("kaya was never wearing a collar"), {**ok, "result": {"moments": [
                    {"start": 1210, "end": 1220, "stance": "own_view", "category": "creator_drama", "severity": 4,
                     "quote": "kaya was never wearing a collar", "why": "w"}]}}),
                (streams[1], win("a quiet bad take"), {**ok, "result": {"moments": [
                    {"start": 900, "end": 910, "stance": "own_view", "category": "other", "severity": 5,
                     "quote": "a quiet bad take", "why": "w"}]}})]
    cands = reel.candidates({**st, "screen_min_severity": 4}, screened, sig)
    assert [(c["vid"], c["start"]) for c in cands] == [("v2", 50.0), ("v1", 1210), ("v2", 900), ("v2", 2400.0)]
    by = {(c["vid"], c["start"]): c for c in cands}
    assert by[("v1", 1210)]["rank"] == 4 + 3 and [s["kind"] for s in by[("v1", 1210)]["signals"]] == ["lsf"]
    assert by[("v2", 50.0)]["severity"] == 0 and by[("v2", 50.0)]["quote"] == "" and by[("v2", 50.0)]["rank"] == 6 + 2
    assert by[("v2", 900)]["rank"] == 5 and by[("v2", 2400.0)]["rank"] == 4 + 1
    plain = reel.candidates({**st, "screen_min_severity": 4, "signal_max_lsf": 0, "signal_max_chat": 0}, screened, sig)
    assert [(c["vid"], c["start"]) for c in plain] == [("v1", 1210), ("v2", 900)]
    assert reel.candidates({**st, "screen_min_severity": 4}, screened)[0]["start"] == 900   # no signals: by severity
    note = reel.signal_note(by[("v1", 1210)]["signals"])
    assert "900 comments" in note and "someone" not in note
    [pub] = reel.public_signals(by[("v1", 1210)]["signals"])
    assert set(pub) == {"kind", "t", "title", "comments", "permalink", "how"}


def test_lowfill_builds_never_ask_the_new_judge(sub_project, monkeypatch):
    root, cfg = sub_project
    fake = FakeClaude()
    monkeypatch.setattr("subprocess.run", fake)
    assert reel.build(cfg, WEEK, yes=True, low_budget=[0]) == "written"
    kinds = {"j" if "keep" in a[a.index("--json-schema") + 1] else "o" for a, _ in fake.calls if "--json-schema" in a}
    assert "j" not in kinds                     # the backfill's rebuild asked no judge (and no chat check)
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert out["clips"] == [] and out["version"] == reel.VERSION - 1   # so the backfill task rebuilds it later
    assert reel.build(cfg, WEEK, yes=True) == "written"
    out = json.loads((root / "reels" / f"{WEEK}.json").read_text())
    assert len(out["clips"]) == 1 and out["version"] == reel.VERSION


def test_signals_only_tie_to_the_moment_they_point_at():
    m = {"vid": "v1", "start": 5326.0, "end": 5400.0}
    lsf = lambda t: {"kind": "lsf", "vid": "v1", "t": t}
    chat = lambda t: {"kind": "chat", "vid": "v1", "t": t}
    assert reel.near(lsf(5200.0), m) and reel.near(lsf(5440.0), m)          # its 3-minute stretch overlaps
    assert not reel.near(lsf(5651.0), m) and not reel.near(lsf(5000.0), m)  # a post about a neighbouring moment
    assert reel.near(chat(5640.0), m) and not reel.near(chat(5200.0), m)    # chat reacts after, not before
    assert not reel.near({**lsf(5340.0), "vid": "v2"}, m)
