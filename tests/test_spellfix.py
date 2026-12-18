"""spellfix.py candidates: names found mid-sentence, look-alike pairs, nothing written to transcripts."""
import json

import spellfix


def words(text, score=0.8):
    return [{"word": w, "start": 0, "end": 0, "score": score} for w in text.split()]


def seg(start, text, score=0.8):
    return {"start": start, "end": start + 2, "text": text, "words": words(text, score)}


def test_phonetic_merges_spellings():
    assert spellfix.phonetic("Hassan") == spellfix.phonetic("Hasan") == spellfix.phonetic("Hasaan")
    assert spellfix.phonetic("Piker") == spellfix.phonetic("Pyker")
    assert spellfix.phonetic("Destiny") != spellfix.phonetic("Hasan")


def test_word_forms_are_not_misspellings():
    for a, b in [("Democrat", "Democrats"), ("Israel", "Israeli"), ("Israel", "Israel's"), ("Iran", "Iranian"),
                 ("America", "American"), ("Palestinian", "Palestinians"), ("REPUBLICAN", "Republican")]:
        assert spellfix.same_word(a, b), (a, b)
    for a, b in [("Hassan", "Hasan"), ("Iran", "Iraq"), ("Piker", "Pyker")]:
        assert not spellfix.same_word(a, b), (a, b)


def test_names_skip_sentence_starts_and_stopwords():
    s = seg(0, "Yeah I think Hassan Piker said it. Then Destiny replied, OK fine.")
    got = [n for n, _ in spellfix.names_in(s)]
    assert got == ["Hassan Piker", "Destiny"]  # "Yeah"/"Then" start sentences, "I"/"OK" are stopwords


def test_scan_finds_variants_and_leaves_transcripts_alone(tmp_path):
    d = tmp_path / "t"; d.mkdir()
    docs = {
        "v1": [seg(0, "so Hasan said this."), seg(5, "and Hasan said that."), seg(9, "then Hasan left.")],
        "v2": [seg(0, "and Hassan said this.", 0.3), seg(5, "but Hassan was wrong.", 0.3)],
    }
    for vid, segs in docs.items():
        (d / f"{vid}.json").write_text(json.dumps({"video_id": vid, "segments": segs}))
    (d / "large-v3").mkdir()
    (d / "large-v3" / "v1.json").write_text(json.dumps({"video_id": "v1", "segments": [seg(0, "and Hasaan x.")]}))
    before = {p: p.read_bytes() for p in d.rglob("*.json")}
    names, pairs = spellfix.scan([d], {}, min_count=2)
    by = {r["name"]: r for r in names}
    assert by["Hasan"]["count"] == 3 and by["Hasan"]["vods"] == 1
    assert by["Hassan"]["mean_score"] == "0.300" and by["Hassan"]["low_share"] == "1.00"
    assert "Hasaan" not in by  # subfolder (other model's copy) skipped
    assert [(p["common"], p["rare"]) for p in pairs] == [("Hasan", "Hassan")]
    assert before == {p: p.read_bytes() for p in d.rglob("*.json")}


def _setup_review(tmp_path, n_pairs=3):
    out = tmp_path / "sf"; out.mkdir()
    pairs = [{"common": "Hassan", "common_count": 1650, "rare": "Hasan", "rare_count": 1115, "why": "sounds alike",
              "in_glossary": "", "rare_examples": ""},
             {"common": "Iran", "common_count": 2067, "rare": "Iraq", "rare_count": 267, "why": "x",
              "in_glossary": "", "rare_examples": ""},
             {"common": "Israel", "common_count": 8805, "rare": "Isretel", "rare_count": 2, "why": "x",
              "in_glossary": "", "rare_examples": ""}][:n_pairs]
    spellfix.write_tsv(out / "variants.tsv", pairs, list(pairs[0]))
    names = [{"name": n, "count": c, "vods": 1, "mean_score": "", "low_share": "", "examples": f"v1@0s: and {n} said"}
             for n, c in [("Hassan", 1650), ("Hasan", 1115), ("Iran", 2067), ("Iraq", 267), ("Israel", 8805),
                          ("Isretel", 2)]]
    spellfix.write_tsv(out / "names.tsv", names, list(names[0]))
    return out


def fake_ask(calls):
    def ask(text, st):
        calls.append(text)
        ans = []
        for line in text.splitlines():
            if line.startswith("["):
                i = int(line[1:line.index("]")])
                if "Hassan" in line:
                    ans.append(dict(id=i, verdict="misspelling", wrong="Hassan", right="Hasan", confidence="high",
                                    scope="some contexts", keep_when="Hassan Nasrallah", note="streamer"))
                elif "Isretel" in line:
                    ans.append(dict(id=i, verdict="misspelling", wrong="Isretel", right="Israel", confidence="medium",
                                    scope="everywhere", keep_when="", note=""))
                elif "Iraq" in line:
                    ans.append(dict(id=i, verdict="different", wrong="", right="", confidence="high", scope="",
                                    keep_when="", note=""))
                    ans.append(dict(id=99, verdict="misspelling", wrong="Iran", right="Iraq", confidence="high",
                                    scope="", keep_when="", note="bad id is ignored"))
        return {"answers": ans}
    return ask


def test_review_proposes_only_misspellings_and_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(spellfix.claude_gate, "blocked", lambda src: None)
    out = _setup_review(tmp_path)
    st = {**spellfix.REVIEW_DEFAULTS, "batch": 2, "max_batches": 10}
    calls = []
    stats = spellfix.review(out, st, ask=fake_ask(calls))
    assert stats["asked"] == 2 and stats["proposals"] == 2
    rows = spellfix.read_tsv_utf8(out / "proposals.tsv")
    assert [(r["wrong"], r["right"], r["approve"]) for r in rows] == [("Hassan", "Hasan", ""), ("Isretel", "Israel", "")]
    assert rows[0]["keep_when"] == "Hassan Nasrallah"
    # owner approves one; a rerun asks nothing (cache) and keeps the approval
    rows[0]["approve"] = "y"
    spellfix.write_tsv(out / "proposals.tsv", rows, spellfix.PROPOSAL_FIELDS)
    stats = spellfix.review(out, st, ask=fake_ask(calls))
    assert stats["asked"] == 0 and stats["cached"] == 2 and len(calls) == 2
    assert spellfix.read_tsv_utf8(out / "proposals.tsv")[0]["approve"] == "y"


def test_review_caps_batches_and_stops_when_claude_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(spellfix.claude_gate, "blocked", lambda src: None)
    out = _setup_review(tmp_path)
    calls = []
    stats = spellfix.review(out, {**spellfix.REVIEW_DEFAULTS, "batch": 1, "max_batches": 1}, ask=fake_ask(calls))
    assert stats["asked"] == 1 and len(calls) == 1

    def down(text, st):
        raise spellfix.claude_gate.Unavailable("usage limit: test")
    stats = spellfix.review(out, {**spellfix.REVIEW_DEFAULTS, "batch": 1, "max_batches": 5}, ask=down)
    assert stats["asked"] == 0 and stats["cached"] == 1 and "usage limit" in stats["stopped"]
