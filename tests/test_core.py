"""Audit chain, budget, security, checks and media units."""
import io

import httpx
import pytest
from PIL import Image
from sqlalchemy import select, text, update

from shortforge import audit, budget, db, security, telemetry
from shortforge.agents.models import MockLlm
from shortforge.checks import check
from shortforge.media import ingest
from shortforge.media.ffmpeg import MediaError, probe
from shortforge.media.render import chunk
from shortforge.schemas import Brief, ScriptSet, Segment


# --- audit ---
def _three():
    with db.session() as s:
        for i in range(3):
            audit.record(s, tenant="t", actor="a", action=f"x{i}", target="j", usd=i)


def test_audit_chain_verifies():
    _three()
    with db.session() as s:
        assert audit.verify(s) == (True, 3)


@pytest.mark.parametrize("tamper", ["edit", "delete"])
def test_audit_detects_tampering(tamper):
    _three()
    with db.session() as s:
        if s.get_bind().dialect.name == "postgresql":  # an attacker with owner rights
            s.execute(text("ALTER TABLE audit DISABLE TRIGGER ALL"))
        seq = s.scalars(select(db.Audit.seq).order_by(db.Audit.seq)).all()[1]
        if tamper == "edit":
            s.execute(update(db.Audit).where(db.Audit.seq == seq).values(detail={"usd": 999}))
        else:
            s.delete(s.get(db.Audit, seq))
    with db.session() as s:
        assert audit.verify(s)[0] is False


# --- budget ---
def test_reserve_counts_other_approved_jobs(make_job, cfg):
    cfg(tenant_daily_usd=10, job_max_usd=8)
    make_job(status="approved", approved_usd=6.0)
    b = make_job(status="awaiting_approval")
    with db.session() as s:
        with pytest.raises(budget.BudgetExceeded, match="daily"):
            budget.reserve(s, s.merge(b), 5.0)
        budget.reserve(s, s.merge(b), 4.0)


def test_reserve_does_not_double_count_spent_money(make_job, cfg):
    cfg(tenant_daily_usd=10)
    a, b = make_job(status="rendering", approved_usd=6.0), make_job(status="awaiting_approval")
    with db.session() as s:
        budget.book(s, a, "video", "k1", 6.0, flow="video.generate")
    with db.session() as s:
        budget.reserve(s, s.merge(b), 4.0)


def test_job_limit(make_job, cfg):
    cfg(job_max_usd=1)
    with db.session() as s, pytest.raises(budget.BudgetExceeded, match="per-job"):
        budget.reserve(s, s.merge(make_job()), 1.01)


def test_cost_is_booked_once(make_job):
    j = make_job()
    for _ in range(2):
        with db.session() as s:
            budget.book(s, j, "video", "same", 1.0, flow="video.generate")
    with db.session() as s:
        assert budget.spent(s, job_id=j.id) == 1.0


def test_shot_cannot_exceed_approval(make_job):
    j = make_job(approved_usd=1.0)
    with db.session() as s:
        budget.check_shot(s, j, 0.5, 0.5)
        with pytest.raises(budget.BudgetExceeded):
            budget.check_shot(s, j, 0.5, 0.6)


# --- security ---
@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost/", "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/",
    "http://100.64.0.1/", "ftp://example.com/", "file:///etc/passwd", "http://u:p@example.com/",
    "http://8.8.8.8:22/"])
def test_ssrf_blocked(url):
    with pytest.raises(security.UnsafeURL):
        security.safe_fetch(url, io.BytesIO(), 1000)


def test_ssrf_blocked_after_redirect():
    t = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "http://127.0.0.1/"}))
    with httpx.Client(transport=t) as c, pytest.raises(security.UnsafeURL):
        security.safe_fetch("http://8.8.8.8/", io.BytesIO(), 1000, c)


def test_fetch_size_cap():
    t = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 2000))
    with httpx.Client(transport=t) as c, pytest.raises(security.UnsafeURL, match="larger"):
        security.safe_fetch("http://8.8.8.8/", io.BytesIO(), 1000, c)


def test_review_links(monkeypatch):
    q = dict(p.split("=") for p in security.review_query("job1").split("&"))
    exp, sig = int(q["exp"]), q["sig"]
    assert security.review_valid("job1", exp, sig)
    assert not security.review_valid("job2", exp, sig)
    assert not security.review_valid("job1", exp + 1, sig)
    monkeypatch.setattr(security.time, "time", lambda: exp + 1)
    assert not security.review_valid("job1", exp, sig)


def test_logs_are_redacted():
    e = telemetry.redact(None, "", {"event": "x", "api_key": "v", "email": "a@b.c", "job": "j",
                                    "msg": "Bearer abc.def and sf_" + "a" * 30})
    assert e["api_key"] == e["email"] == "[redacted]"
    assert "abc.def" not in e["msg"] and "aaaa" not in e["msg"] and e["job"] == "j"


# --- script checks: each must catch its defect, and a clean script must pass ---
def _scripts(brief, source) -> ScriptSet:
    return ScriptSet.model_validate(MockLlm._scripts(
        f"<brief>{brief.model_dump_json()}</brief><source>{source.text}</source>"))


def test_clean_script_passes(brief, source):
    assert check(_scripts(brief, source), brief, source)[0] == []


@pytest.mark.parametrize("mutate, expect", [
    (lambda s: setattr(s.shorts[0], "hook", "Grow 300% this week"), "not in the source: 300"),
    (lambda s: setattr(s.shorts[0], "cta", "Results guaranteed"), "prohibited"),
    (lambda s: setattr(s.shorts[0], "source_quotes", ["Acme is the best ever"]), "not verbatim"),
    (lambda s: setattr(s.shorts[0], "post_caption", "go to https://x.y"), "remove links"),
    (lambda s: setattr(s.shorts[1], "hook", s.shorts[0].hook), "different hooks"),
    (lambda s: s.shorts.pop(), "expected 2 variants"),
    (lambda s: setattr(s.shorts[0].beats[0], "visual", "clip"), "no podcast footage"),
    (lambda s: setattr(s.shorts[0].beats[0], "visual", "image"), "does not exist"),
    (lambda s: setattr(s.shorts[0].beats[0], "prompt", " "), "needs a prompt"),
    (lambda s: [setattr(b, "seconds", 25) for b in s.shorts[0].beats], "too long"),
])
def test_bad_scripts_are_caught(brief, source, mutate, expect):
    s = _scripts(brief, source)
    mutate(s)
    assert any(expect in h for h in check(s, brief, source)[0])


def test_timestamps_do_not_count_as_source_numbers(brief, source):
    source.text = "[300.0-305.0] " + source.text
    s = _scripts(brief, source)
    s.shorts[0].hook = "Save 300 hours"
    assert any("300" in h for h in check(s, brief, source)[0])


# --- media ---
def test_caption_chunks_cover_the_beat():
    c = chunk("one two three four five six seven", 2.0, 5.0)
    assert c[0].start == 2.0 and c[-1].end == pytest.approx(5.0)
    assert all(a.end == b.start for a, b in zip(c, c[1:], strict=False))


def test_condense_keeps_punchy_windows_in_order():
    dull = [Segment(start=i, end=i + 1, text="and so on and so forth then") for i in range(0, 400, 5)]
    dull[60].text = "The biggest mistake? We lost 40 customers because nobody asked why"
    out = ingest.condense(dull, 1500)
    assert dull[60] in out and out == sorted(out, key=lambda s: s.start)
    assert sum(len(s.text) + 16 for s in out) <= 1500


async def test_playlist_disguised_as_media_is_refused(tmp_path):
    f = tmp_path / "evil.mp4"
    f.write_text("#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
    with pytest.raises(MediaError):
        await probe(f)


def test_image_metadata_is_stripped(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    ex = Image.Exif()
    ex[0x010F] = "SecretCam"
    Image.new("RGB", (50, 50)).save(src, exif=ex)
    ingest._clean_image(str(src), dst)
    assert not Image.open(dst).getexif()


def test_unreadable_image(tmp_path):
    (tmp_path / "x.jpg").write_text("nope")
    with pytest.raises(ingest.InputError):
        ingest._clean_image(str(tmp_path / "x.jpg"), tmp_path / "y.jpg")


def test_brief_validation():
    with pytest.raises(ValueError):
        Brief(source_kind="url", brand="a", audience="b")
    assert Brief(source_kind="url", rights_confirmed=True, brand="a", audience="b", url="https://a.co", platform="stories",
                 target_seconds=40).target_seconds == 15


def test_secrets_never_default():
    from shortforge.config import Settings
    with pytest.raises(ValueError):
        Settings(_env_file=None, signing_key="short", audit_key="a" * 32)


@pytest.mark.parametrize("code, error", [(403, ingest.InputError), (503, httpx.HTTPStatusError)])
async def test_site_refusal_is_a_user_error_but_an_outage_retries(code, error, tmp_path, monkeypatch):
    def refuse(url, f, n):
        r = httpx.Response(code, request=httpx.Request("GET", url))
        r.raise_for_status()
    monkeypatch.setattr(ingest, "safe_fetch", refuse)
    with pytest.raises(error):
        await ingest._fetch("https://a.co", tmp_path / "x")


async def test_transcription_hands_whisper_decoded_audio(tmp_path, monkeypatch, cfg):
    """Regression: giving faster-whisper a path crashes on current PyAV, so it must get an array."""
    import subprocess
    import sys
    import types

    import numpy as np
    got = {}

    class Model:
        def __init__(self, *a, **k): ...

        def transcribe(self, audio, **k):
            got["audio"] = audio
            seg = types.SimpleNamespace
            return [seg(start=0, end=1, text=" hello "), seg(start=2, end=2, text="empty")], None
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    cfg(mode="live")
    src = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", str(src)], check=True)
    out = await ingest.transcribe(str(src), 2, tmp_path)
    assert isinstance(got["audio"], np.ndarray) and got["audio"].dtype == np.float32
    assert len(got["audio"]) == pytest.approx(32_000, rel=0.1) and abs(got["audio"]).max() <= 1
    assert [s.text for s in out] == ["hello"]


async def test_benchmark_runs(capsys, monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "evals"))
    import benchmark
    await benchmark.main()
    assert "LLM cost per plan" in capsys.readouterr().out
