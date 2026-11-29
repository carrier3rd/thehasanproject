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
