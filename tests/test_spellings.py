"""spellings.py: approved spelling fixes applied at load time; transcript files untouched; old quotes still match."""
import json
import sqlite3

import reel
import spellfix
import spellings
import yaml

from conftest import REPO, run, seg, transcript


def small_project(tmp_path):
    cfg = yaml.safe_load((REPO / "config.yaml").read_text())
    cfg.update(channel_name="teststreamer", log_channels=["teststreamer"], site_domain="localhost",
               spellfix_fixes=str(tmp_path / "fixes.tsv"))
    cfg.pop("private_dir", None)
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(cfg))
    from common import P, load_config, make_dirs
    c = load_config(p)
    make_dirs(c)
    tr = P(c, "transcripts") / "v7.json"
    tr.write_text(json.dumps(transcript("v7", [seg(1, 6, "Hasan", "Hassan here, welcome back everybody."),
                                                seg(7, 12, "Hasan", "Today we talk about rent control.")])))
    return tmp_path, p, tr


def fx(*rows):
    return spellings.compile_fixes([dict(zip(["wrong", "right", "keep_prev", "keep_next"], r)) for r in rows])


def test_whole_word_case_sensitive_with_exceptions():
    f = fx(("Hassan", "Hasan", "mehdi", "nasrallah"), ("Hassan's", "Hasan's", "", ""), ("Kiev", "Kyiv", "chicken", ""),
           ("Zoran", "Zohran", "", ""), ("Chiose", "Chi Ossé", "", ""))
    t = spellings.fix_text
    assert t("Hassan said Zoran won.", f) == "Hasan said Zohran won."
    assert t("Hassan's take", f) == "Hasan's take"
    assert t("Hassan Nasrallah and Mehdi Hassan", f) == "Hassan Nasrallah and Mehdi Hassan"
    assert t("Kiev, not chicken Kiev", f) == "Kyiv, not chicken Kiev"
    assert t("Hassanabi and hassan and Zorans", f) == "Hassanabi and hassan and Zorans"
    assert t("Chiose spoke", f) == "Chi Ossé spoke"
    assert t("anything", fx()) == "anything"
    assert fx(("A", "B", "", "")).get("sig") != fx(("A", "C", "", "")).get("sig")


def test_old_quotes_still_match_fixed_text():
    spellings.set_active(fx(("Hassan", "Hasan", "", ""), ("Zoran", "Zohran", "", "")))
    try:
        text = reel.norm("so Hasan thinks Zohran will win")
        assert reel.quoted("Hassan thinks Zoran will win", text)
        assert reel.quoted("Hasan thinks Zohran will win", text)
        assert not reel.quoted("Hassan thinks Mamdani will win", text)
    finally:
        spellings.set_active(spellings.compile_fixes([]))


def test_export_takes_approved_rows(tmp_path):
    p = tmp_path / "proposals.tsv"
    spellfix.write_tsv(p, [{"approve": "y", "wrong": "Hassan", "right": "Hasan", "scope": "some contexts"},
                           {"approve": "n", "wrong": "Pike", "right": "Piker"},
                           {"approve": "", "wrong": "Zorn", "right": "Zohran"},
                           {"approve": "y", "wrong": "Hassan", "right": "Hassan Piker"},
                           {"approve": "Y", "wrong": "Zoran", "right": "Zohran"}], spellfix.PROPOSAL_FIELDS)
    dest = tmp_path / "fixes.tsv"
    s = spellfix.export(p, dest)
    rows = spellings.read(dest)
    assert [(r["wrong"], r["right"]) for r in rows] == [("Hassan", "Hasan"), ("Zoran", "Zohran")]
    assert rows[0]["keep_next"].startswith("nasrallah") and s["duplicates_skipped"] == ["Hassan -> Hassan Piker"]
    rows[1]["keep_prev"] = "mayor"                                   # an edit by hand survives a re-export
    spellfix.write_tsv(dest, rows, spellings.FIELDS)
    spellfix.export(p, dest)
    assert spellings.read(dest)[1]["keep_prev"] == "mayor"


def test_build_db_applies_fixes_and_keeps_the_file(tmp_path):
    root, cfg_path, tr = small_project(tmp_path)
    raw = tr.read_text()
    run(root, "build_db.py")
    db = sqlite3.connect(root / "archive" / "archive.db")
    assert "Hassan" in " ".join(r[0] for r in db.execute("SELECT text FROM turns"))
    (root / "fixes.tsv").write_text("wrong\tright\tkeep_prev\tkeep_next\tnote\nHassan\tHasan\t\t\t\n", encoding="utf-8")
    out = run(root, "build_db.py").stdout
    assert "reloaded 1" in out
    text = " ".join(r[0] for r in db.execute("SELECT text FROM turns"))
    assert "Hasan" in text and "Hassan" not in text
    assert tr.read_text() == raw                                     # the transcript file is never changed
    assert "reloaded 0" in run(root, "build_db.py").stdout


def test_any_case_rows_match_every_capitalisation_and_write_the_right_form():
    f = spellings.compile_fixes([
        {"wrong": "Hassan", "right": "Hasan", "keep_prev": "mehdi", "keep_next": "nasrallah", "any_case": "y"},
        {"wrong": "Walls", "right": "Waltz", "any_case": ""}])
    t = spellings.fix_text
    assert t("hassan and HASSAN and Hassan", f) == "Hasan and Hasan and Hasan"
    assert t("mehdi hassan, hassan nasrallah", f) == "mehdi hassan, hassan nasrallah"
    assert t("Tim Walls built walls", f) == "Tim Waltz built walls"
    assert f["sig"] != spellings.compile_fixes([{"wrong": "Hassan", "right": "Hasan", "keep_prev": "mehdi",
                                                 "keep_next": "nasrallah"}, {"wrong": "Walls", "right": "Waltz"}])["sig"]


def test_vod_sig_counts_only_fixes_that_occur_in_the_vod():
    f = spellings.compile_fixes([{"wrong": "Hassan", "right": "Hasan", "any_case": "y"},
                                 {"wrong": "Zoran", "right": "Zohran"}])
    g = spellings.compile_fixes([{"wrong": "Hassan", "right": "Hasan", "any_case": "y"},
                                 {"wrong": "Zoran", "right": "Zohran"}, {"wrong": "Walls", "right": "Waltz"}])
    texts = ["hassan here", "Zoran won"]
    assert spellings.vod_sig(texts, f) == spellings.vod_sig(texts, g)    # a fix this VOD never has: same sig
    assert spellings.vod_sig(texts + ["Walls said"], f) != spellings.vod_sig(texts + ["Walls said"], g)
    assert spellings.vod_sig(["nothing to fix"], f) == ""
    h = spellings.compile_fixes([{"wrong": "Hassan", "right": "Hassan Abi", "any_case": "y"},
                                 {"wrong": "Zoran", "right": "Zohran"}])
    assert spellings.vod_sig(texts, f) != spellings.vod_sig(texts, h)    # changing a fix it has: new sig


def test_build_db_skips_vods_a_new_fix_cannot_touch(tmp_path):
    root, cfg_path, tr = small_project(tmp_path)
    head = "wrong\tright\tkeep_prev\tkeep_next\tany_case\tnote\n"
    (root / "fixes.tsv").write_text(head + "Hassan\tHasan\t\t\t\t\n", encoding="utf-8")
    run(root, "build_db.py")
    (root / "fixes.tsv").write_text(head + "Hassan\tHasan\t\t\t\t\nKiev\tKyiv\t\t\t\t\n", encoding="utf-8")
    assert "reloaded 0" in run(root, "build_db.py").stdout            # Kiev never occurs in v7
