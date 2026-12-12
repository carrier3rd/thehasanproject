"""The owner's blind voice tests, served by the site behind private links: /voice-test/<token>/ (Hasan) and
/voice-test-destiny/<token>/ (Destiny's labels in the Destiny archive, added 2026-12-12 at the owner's request:
"put it on the hasan project where that other labeling page was"). Each set has its own folder and token.

Measures how well the archive names speakers: the owner listens to short clips and says who is talking; the
archive's own labels stay in key.json, which is never served. Everything lives in qa/voice-test/ (gitignored, on
the server only; Destiny's is qa/voice-test-destiny/): clips/*.ogg and clips.json (made on the PC), token.txt (the
private part of the link), labels.json (the owner's answers, written here). No token file, no page: every route of
that set answers 404. key.json (the archive's answers) is never served.
"""
from __future__ import annotations

import hmac
import html
import json
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from common import ROOT

PAGE = ROOT / "web" / "voicetest.html"
WHO = {"other", "several", "none", "unsure"}     # plus the set's own person
# url prefix -> (config key, default folder, person, help line)
SETS = {
    "voice-test": ("voice_test_dir", "qa/voice-test", "Hasan",
                   "60 short clips from two streams, shuffled. Pick who you hear. If it's not Hasan and you know who it "
                   "is, type the name."),
    "voice-test-destiny": ("voice_test_destiny_dir", "qa/voice-test-destiny", "Destiny",
                           "60 short clips from Destiny podcast-feed episodes across 2026, shuffled. Pick who you hear. "
                           "If it's not Destiny and you know who it is, type the name. The words under each clip are "
                           "the transcript, so what is said can tell you who it is, too."),
}
CLIP = re.compile(r"c\d{2,3}")
HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}


def add_routes(app: FastAPI, cfg: dict) -> None:
    for prefix, (cfg_key, default, person, help_) in SETS.items():
        _add_set(app, prefix, ROOT / cfg.get(cfg_key, default), person, help_)


def _add_set(app: FastAPI, prefix: str, folder: Path, person: str, help_: str) -> None:
    who_ok = WHO | {person.lower()}

    def check(token: str) -> None:
        tf = folder / "token.txt"
        real = tf.read_text(encoding="utf-8").strip() if tf.is_file() else ""
        if len(real) < 16 or not hmac.compare_digest(token.encode(), real.encode()):
            raise HTTPException(404, "not found")

    def clip_ids() -> set[str]:
        return {c["id"] for c in json.loads((folder / "clips.json").read_text(encoding="utf-8"))}

    def labels_file() -> Path:
        return folder / "labels.json"

    @app.get(f"/{prefix}/{{token}}")
    def vt_slash(token: str):
        check(token)
        return RedirectResponse(f"/{prefix}/{token}/", headers=HEADERS)

    @app.get(f"/{prefix}/{{token}}/")
    def vt_page(token: str):
        check(token)
        page = (PAGE.read_text(encoding="utf-8").replace("{{PERSON}}", html.escape(person))
                .replace("{{person}}", person.lower()).replace("{{HELP}}", html.escape(help_)))
        return HTMLResponse(page, headers=HEADERS)

    @app.get(f"/{prefix}/{{token}}/clips.json")
    def vt_clips(token: str):
        check(token)
        return FileResponse(folder / "clips.json", headers=HEADERS)

    @app.get(f"/{prefix}/{{token}}/labels")
    def vt_labels(token: str):
        check(token)
        f = labels_file()
        return JSONResponse(json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}, headers=HEADERS)

    @app.get(f"/{prefix}/{{token}}/clips/{{name}}")
    def vt_audio(token: str, name: str):
        check(token)
        cid = name.removesuffix(".ogg")
        if not name.endswith(".ogg") or not CLIP.fullmatch(cid) or not (folder / "clips" / name).is_file():
            raise HTTPException(404, "not found")
        return FileResponse(folder / "clips" / name, media_type="audio/ogg", headers=HEADERS)

    @app.post(f"/{prefix}/{{token}}/save")
    async def vt_save(token: str, request: Request):
        check(token)
        raw = await request.body()
        if len(raw) > 100_000:
            raise HTTPException(413, "too large")
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "send JSON")
        known = clip_ids()
        if not isinstance(body, dict) or not set(body) <= known:
            raise HTTPException(400, "unknown clip")
        clean = {}
        for cid, lab in body.items():
            if not isinstance(lab, dict):
                raise HTTPException(400, "bad answer")
            who, name = lab.get("who"), str(lab.get("name", ""))[:80]
            if who is not None and who not in who_ok:
                raise HTTPException(400, "bad answer")
            clean[cid] = {k: v for k, v in (("who", who), ("name", name)) if v}
        tmp = labels_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(clean, indent=1), encoding="utf-8")
        tmp.replace(labels_file())
        return JSONResponse({"ok": True, "saved": len(clean)}, headers=HEADERS)
