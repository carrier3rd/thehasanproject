import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import voicetest

TOKEN = "t" * 24


@pytest.fixture
def client(tmp_path):
    (tmp_path / "clips").mkdir()
    (tmp_path / "clips" / "c01.ogg").write_bytes(b"OggS fake")
    (tmp_path / "clips.json").write_text(json.dumps([{"id": "c01", "stream": "A", "len": 3.0, "text": "hi"},
                                                     {"id": "c02", "stream": "B", "len": 4.0, "text": "yo"}]))
    (tmp_path / "key.json").write_text(json.dumps({"c01": {"system": "Hasan"}}))
    app = FastAPI()
    voicetest.add_routes(app, {"voice_test_dir": str(tmp_path)})
    return TestClient(app), tmp_path


def test_no_token_file_means_no_page(client):
    c, d = client
    assert c.get(f"/voice-test/{TOKEN}/").status_code == 404


def test_page_clips_and_saving(client):
    c, d = client
    (d / "token.txt").write_text(TOKEN + "\n")
    assert c.get("/voice-test/wrong-token-wrong-token/").status_code == 404
    r = c.get(f"/voice-test/{TOKEN}/")
    assert r.status_code == 200 and "Who is talking?" in r.text and "noindex" in r.headers["x-robots-tag"]
    assert c.get(f"/voice-test/{TOKEN}", follow_redirects=False).status_code == 307
    assert [x["id"] for x in c.get(f"/voice-test/{TOKEN}/clips.json").json()] == ["c01", "c02"]
    assert c.get(f"/voice-test/{TOKEN}/clips/c01.ogg").content == b"OggS fake"
    assert c.get(f"/voice-test/{TOKEN}/key.json").status_code == 404          # the archive's answers stay hidden
    assert c.get(f"/voice-test/{TOKEN}/clips/..%2Fkey.json").status_code == 404
    assert c.get(f"/voice-test/{TOKEN}/labels").json() == {}
    r = c.post(f"/voice-test/{TOKEN}/save", content=json.dumps({"c01": {"who": "hasan"}, "c02": {"name": "Will"}}))
    assert r.json() == {"ok": True, "saved": 2}
    assert c.get(f"/voice-test/{TOKEN}/labels").json() == {"c01": {"who": "hasan"}, "c02": {"name": "Will"}}
    assert c.post(f"/voice-test/{TOKEN}/save", content=json.dumps({"c99": {"who": "hasan"}})).status_code == 400
    assert c.post(f"/voice-test/{TOKEN}/save", content=json.dumps({"c01": {"who": "bob"}})).status_code == 400
    assert c.post(f"/voice-test/wrong-token-wrong-token/save", content="{}").status_code == 404


def test_short_token_refused(client):
    c, d = client
    (d / "token.txt").write_text("short")
    assert c.get("/voice-test/short/").status_code == 404


def test_destiny_set_has_its_own_link_answers_and_person(tmp_path):
    h, d = tmp_path / "h", tmp_path / "d"
    for f, who in ((h, "stream"), (d, "ep")):
        (f / "clips").mkdir(parents=True)
        (f / "clips" / "c01.ogg").write_bytes(b"OggS fake")
        (f / "clips.json").write_text(json.dumps([{"id": "c01", who: "x", "len": 3.0, "text": "hi"}]))
        (f / "key.json").write_text("{}")
    (h / "token.txt").write_text("h" * 24)
    (d / "token.txt").write_text("d" * 24)
    app = FastAPI()
    voicetest.add_routes(app, {"voice_test_dir": str(h), "voice_test_destiny_dir": str(d)})
    c = TestClient(app)
    page = c.get(f"/voice-test-destiny/{'d' * 24}/").text
    assert "Destiny voice test" in page and '["destiny", "Destiny"]' in page and "{{" not in page
    assert '["hasan", "Hasan"]' in c.get(f"/voice-test/{'h' * 24}/").text
    assert c.get(f"/voice-test-destiny/{'h' * 24}/").status_code == 404          # each set has its own token
    assert c.get(f"/voice-test/{'d' * 24}/").status_code == 404
    assert c.get(f"/voice-test-destiny/{'d' * 24}/key.json").status_code == 404
    assert c.post(f"/voice-test-destiny/{'d' * 24}/save", content=json.dumps({"c01": {"who": "destiny"}})).status_code == 200
    assert c.post(f"/voice-test/{'h' * 24}/save", content=json.dumps({"c01": {"who": "destiny"}})).status_code == 400
    assert json.loads((d / "labels.json").read_text()) == {"c01": {"who": "destiny"}}
    assert not (h / "labels.json").exists()
