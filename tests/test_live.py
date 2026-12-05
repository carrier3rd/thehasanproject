"""The live draft transcript (PC live_pc.py -> hub features/live.json -> /api/features/live, live.html)."""
import json
import shutil

from fastapi.testclient import TestClient


def test_live_draft_is_served_and_absent_is_404(project, tmp_path):
    from common import P, load_config
    from webcore import create_app
    root, _ = project
    alt = tmp_path / "proj"
    shutil.copytree(root, alt)
    cfg = load_config(alt / "config.yaml")
    client = TestClient(create_app(cfg, "public"))
    assert client.get("/api/features/live").status_code == 404          # no stream on: the menu shows no Live link
    feat = P(cfg, "features")
    feat.mkdir(parents=True, exist_ok=True)
    doc = {"video_id": "v1", "title": "t", "started": 0, "updated": 1, "covered_s": 900, "ended": False,
           "draft": True, "segments": [{"start": 1.0, "end": 2.0, "speaker": "Hasan", "text": "hello chat"}]}
    (feat / "live.json").write_text(json.dumps(doc), encoding="utf-8")
    got = client.get("/api/features/live")
    assert got.status_code == 200 and got.json()["segments"][0]["text"] == "hello chat"
    assert client.get("/live.html").status_code == 200
