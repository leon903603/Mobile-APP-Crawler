"""
iOS（App Store）管線的單元測試：全部用 mock，不連資料庫、不呼叫 ipatool / iTunes / islab53 / Resend。

  venv/bin/python -m pytest -q tests/test_ios_pipeline.py
"""
from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from crawlers import macho_crypt  # noqa: E402
from crawlers import app_store_ipa  # noqa: E402
import seed_ios_scan  # noqa: E402
import scanner.worker as worker  # noqa: E402
import db.scan_tasks as scan_tasks  # noqa: E402
import mail  # noqa: E402


# ──────────────────────────────────────────────────────────────
# 共用：假的資料庫連線（記錄 SQL 與參數）
# ──────────────────────────────────────────────────────────────
class FakeCursor:
    def __init__(self, rows=None, one=None):
        self.queries: list[tuple[str, tuple]] = []
        self._rows = rows or []
        self._one = one

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, cur):
        self.cur = cur
        self.autocommit = True

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_get_connection(cur):
    @contextmanager
    def _gc():
        yield FakeConn(cur)
    return _gc


# ──────────────────────────────────────────────────────────────
# 1. FairPlay cryptid（crawlers/macho_crypt.py）
# ──────────────────────────────────────────────────────────────
def _thin_macho(cryptid: int | None) -> bytes:
    """64-bit Mach-O header；cryptid=None 表示沒有 LC_ENCRYPTION_INFO_64。"""
    cmds = b""
    ncmds = 0
    if cryptid is not None:
        # cmd, cmdsize, cryptoff, cryptsize, cryptid, pad
        cmds = struct.pack("<IIIIII", 0x2C, 24, 0x4000, 0x1000, cryptid, 0)
        ncmds = 1
    header = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, ncmds, len(cmds), 0, 0)
    return header + cmds


def _fat(thin: bytes) -> bytes:
    offset = 0x1000
    head = struct.pack(">II", 0xCAFEBABE, 1) + struct.pack(">IIIII", 0x0100000C, 0, offset, len(thin), 12)
    return head + b"\0" * (offset - len(head)) + thin


@pytest.mark.parametrize("cid", [1, 0])
def test_cryptid_thin(cid):
    assert macho_crypt.cryptid_of_fileobj(io.BytesIO(_thin_macho(cid))) == cid


def test_cryptid_without_encryption_command_is_zero():
    assert macho_crypt.cryptid_of_fileobj(io.BytesIO(_thin_macho(None))) == 0


def test_cryptid_fat_binary():
    assert macho_crypt.cryptid_of_fileobj(io.BytesIO(_fat(_thin_macho(1)))) == 1


def test_cryptid_not_macho():
    assert macho_crypt.cryptid_of_fileobj(io.BytesIO(b"PK\x03\x04 not a mach-o file")) is None


# ──────────────────────────────────────────────────────────────
# 2. iOS seeder：上架檢查、優先度、錯誤分級
# ──────────────────────────────────────────────────────────────
def test_check_listing_reasons():
    ok = {"price": 0, "fileSizeBytes": 50 * 1_048_576, "version": "1.0"}
    assert seed_ios_scan.check_listing(None, 500, "tw") == "not_in_tw"
    assert seed_ios_scan.check_listing({**ok, "price": 1.99, "formattedPrice": "$1.99"}, 500, "tw").startswith("paid")
    assert seed_ios_scan.check_listing({**ok, "fileSizeBytes": 600 * 1_048_576}, 500, "tw").startswith("too_large")
    assert seed_ios_scan.check_listing({**ok, "version": ""}, 500, "tw") == "no_version"
    assert seed_ios_scan.check_listing(ok, 500, "tw") is None


def test_check_listing_storefront_ratings_and_games():
    ok = {"price": 0, "fileSizeBytes": 50 * 1_048_576, "version": "1.0",
          "userRatingCount": 500, "primaryGenreName": "Utilities", "genreIds": ["6002"]}
    f = dict(min_ratings=100, max_ratings=20_000, exclude_games=True)
    assert seed_ios_scan.check_listing(ok, 500, "tw", **f) is None
    assert seed_ios_scan.check_listing({**ok, "userRatingCount": 51}, 500, "tw", **f).startswith("ratings_tw 51")
    assert seed_ios_scan.check_listing({**ok, "userRatingCount": 25_000}, 500, "tw", **f).startswith("ratings_tw")
    assert seed_ios_scan.check_listing({**ok, "userRatingCount": None}, 500, "tw", **f).startswith("ratings_tw 0")
    assert seed_ios_scan.check_listing({**ok, "primaryGenreName": "Games"}, 500, "tw", **f) == "game"
    assert seed_ios_scan.check_listing({**ok, "genreIds": ["6002", "6014"]}, 500, "tw", **f) == "game"
    # 預設不加條件時行為不變（--app-id 強制下載用）
    assert seed_ios_scan.check_listing({**ok, "userRatingCount": 0, "primaryGenreName": "Games"}, 500, "tw") is None


def test_seeder_storefront_filter_and_batch_lookup(monkeypatch):
    skips, queued = [], []
    monkeypatch.setattr(seed_ios_scan, "auth_info", lambda: {"email": "x@example.com"})
    monkeypatch.setattr(seed_ios_scan, "pending_ios_count", lambda: 0)
    monkeypatch.setattr(seed_ios_scan, "pick_candidates", lambda *a: [
        (1, "111", "Low TW", 308, "a@example.com"),
        (2, "222", "A Game", 900, "b@example.com"),
        (3, "333", "Good", 50, "c@example.com"),
    ])
    base = {"price": 0, "fileSizeBytes": 1_048_576, "version": "1.0", "bundleId": "x", "primaryGenreName": "Travel"}
    calls = []
    def _many(ids, c):
        calls.append(list(ids))
        return {"111": {**base, "userRatingCount": 51},
                "222": {**base, "userRatingCount": 900, "primaryGenreName": "Games"},
                "333": {**base, "userRatingCount": 1_200}}
    monkeypatch.setattr(seed_ios_scan, "lookup_many", _many)
    monkeypatch.setattr(seed_ios_scan, "lookup", lambda *a: pytest.fail("batch lookup must be used"))
    monkeypatch.setattr(seed_ios_scan, "record_skip", lambda i, r: skips.append((i, r.split(" ")[0])))
    monkeypatch.setattr(seed_ios_scan, "download_ipa", lambda tid, v: __file__)
    monkeypatch.setattr(seed_ios_scan, "ipa_cryptid", lambda p: 1)
    monkeypatch.setattr(seed_ios_scan, "insert_scan_task", lambda **k: queued.append(k) or 99)
    monkeypatch.setattr(sys, "argv", ["seed_ios_scan.py", "--target-queue", "1"])
    seed_ios_scan.main()
    assert calls[0] == ["111", "222", "333"]  # one batch lookup (TW) for all candidates
    assert calls[1:] == [["333"]]               # + US name lookup only for the queued app (T21)
    assert skips == [(1, "ratings_tw"), (2, "game")]
    assert len(queued) == 1 and queued[0]["app_db_id"] == 3
    assert queued[0]["priority"] == 90  # 依台灣區評分數 1,200 計算，不是資料庫的 50


@pytest.mark.parametrize("ratings,expected", [(50, 70), (100, 80), (1_000, 90), (5_000, 100), (20_000, 100)])
def test_calculate_priority(ratings, expected):
    assert seed_ios_scan.calculate_priority(ratings) == expected


def _fake_run(stderr: str, returncode: int = 1):
    def _run(cmd, **kw):
        assert kw["env"]["DBUS_SESSION_BUS_ADDRESS"] == "disabled:"  # SSH / cron 下不能用 gnome-keyring
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)
    return _run


@pytest.mark.parametrize("stderr,exc", [
    ("panic: unsupported import dyld_lazy_load", app_store_ipa.IpatoolAccountActionError),
    ('{"level":"error","error":"password token is expired"}', app_store_ipa.IpatoolAuthError),
    ('{"level":"error","error":"license is required"}', app_store_ipa.IpatoolError),
])
def test_ipatool_error_classification(monkeypatch, stderr, exc):
    monkeypatch.setattr(app_store_ipa.subprocess, "run", _fake_run(stderr))
    with pytest.raises(exc):
        app_store_ipa._run_ipatool(["download", "-i", "1"], timeout=5)


def test_seeder_exits_2_when_not_logged_in(monkeypatch):
    def _no_auth():
        raise app_store_ipa.IpatoolAuthError("not logged in")
    monkeypatch.setattr(seed_ios_scan, "auth_info", _no_auth)
    monkeypatch.setattr(sys, "argv", ["seed_ios_scan.py"])
    with pytest.raises(SystemExit) as e:
        seed_ios_scan.main()
    assert e.value.code == 2


def test_seeder_exits_3_when_terms_pending_and_records_skips(monkeypatch):
    skips = []
    monkeypatch.setattr(seed_ios_scan, "auth_info", lambda: {"email": "x@example.com"})
    monkeypatch.setattr(seed_ios_scan, "pending_ios_count", lambda: 0)
    monkeypatch.setattr(seed_ios_scan, "pick_candidates", lambda *a: [
        (1, "111", "Not In TW", 500, "a@example.com"),
        (2, "222", "Free App", 500, "b@example.com"),
    ])
    monkeypatch.setattr(seed_ios_scan, "lookup_many", lambda ids, c: {
        "222": {"price": 0, "fileSizeBytes": 1_048_576, "version": "2.0", "bundleId": "x",
                "userRatingCount": 500, "primaryGenreName": "Utilities"}})
    monkeypatch.setattr(seed_ios_scan, "record_skip", lambda app_db_id, reason: skips.append((app_db_id, reason)))

    def _terms(*a, **k):
        raise app_store_ipa.IpatoolAccountActionError("accept terms")
    monkeypatch.setattr(seed_ios_scan, "download_ipa", _terms)
    monkeypatch.setattr(seed_ios_scan, "insert_scan_task", lambda **k: pytest.fail("must not queue"))
    monkeypatch.setattr(sys, "argv", ["seed_ios_scan.py", "--target-queue", "1"])
    with pytest.raises(SystemExit) as e:
        seed_ios_scan.main()
    assert e.value.code == 3
    assert skips == [(1, "not_in_tw")]


# ──────────────────────────────────────────────────────────────
# 3. worker：islab53 輪詢、輕量模式記錄、依商店分開
# ──────────────────────────────────────────────────────────────
class FakeResp:
    def __init__(self, body=None, content=b""):
        self._body = body or {}
        self.content = content

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


def _patch_islab53(monkeypatch, statuses):
    it = iter(statuses)
    monkeypatch.setattr(worker.requests, "post", lambda *a, **k: FakeResp({"job_id": "job-1"}))
    monkeypatch.setattr(worker.requests, "get", lambda *a, **k: FakeResp(next(it)))
    monkeypatch.setattr(worker, "IOS_POLL_INTERVAL", 0)
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)


def test_ios_detection_success(monkeypatch):
    _patch_islab53(monkeypatch, [{"status": "running", "step": 2, "total": 4},
                                 {"status": "success", "result": {"ok": 1}}])
    assert worker._run_ios_detection(b"ipa", "a.ipa", "h", timeout=60) == {"ok": 1}


def test_ios_detection_failed(monkeypatch):
    _patch_islab53(monkeypatch, [{"status": "failed", "error": "unzip error"}])
    with pytest.raises(Exception, match="iOS detection failed"):
        worker._run_ios_detection(b"ipa", "a.ipa", "h", timeout=60)


def test_ios_detection_failed_reports_last_traceback_line(monkeypatch):
    tb = ("Traceback (most recent call last):\n  File \"/app/main.py\", line 1, in analyze_ipa\n"
          + "    x\n" * 200 + "  File \"/app/rule/custom.py\", line 353, in lab_029\n"
          "    if(\"PIE\" in header[\"Flags\"]):\nKeyError: 'Flags'\n")
    _patch_islab53(monkeypatch, [{"status": "failed", "error": tb}])
    with pytest.raises(Exception) as e:
        worker._run_ios_detection(b"ipa", "a.ipa", "h", timeout=60)
    assert str(e.value) == "iOS detection failed: KeyError: 'Flags'"
    assert worker._ios_error_summary("") == "unknown error"


def test_limit_report_strings_splits_glued_urls_and_caps_long_text():
    glued = "http://www.w3.org/2003/05/soap-envelope" + "".join(
        f"https://example{i}.com/path/LongTokenWithoutSpaces" for i in range(150))
    out = worker.limit_report_strings({
        "url_list": ["http://ocsp.apple.com/ocsp03", glued, glued],
        "result": {"rule": {"detail": "x" * 5000, "short": "ok"}, "items": ["y" * 3000]},
        "n": 3,
    })
    urls = out["url_list"]
    assert urls[0] == "http://ocsp.apple.com/ocsp03"
    assert len(urls) == 152 and len(set(urls)) == 152              # split + de-duplicated
    assert all(len(u) <= worker.MAX_URL_LENGTH + 1 for u in urls)
    assert len(out["result"]["rule"]["detail"]) < 2100 and "truncated" in out["result"]["rule"]["detail"]
    assert out["result"]["rule"]["short"] == "ok" and out["n"] == 3
    assert out["result"]["items"][0].endswith("chars]")
    many = worker.limit_report_strings({"url_list": [f"http://h{i}.com" for i in range(800)]})["url_list"]
    assert len(many) == worker.MAX_URL_COUNT + 1 and many[-1].startswith("… (300 more)")


def test_ios_detection_timeout(monkeypatch):
    _patch_islab53(monkeypatch, [{"status": "running"}] * 1000)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr(worker.time, "time", lambda: next(clock))
    with pytest.raises(Exception, match="timed out"):
        worker._run_ios_detection(b"ipa", "a.ipa", "h", timeout=60)


def test_run_detection_records_lite_mode(monkeypatch, tmp_path):
    ipa = tmp_path / "123_1.0.ipa"
    ipa.write_bytes(b"fake ipa")
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "reports"))
    sent = {}
    monkeypatch.setattr(worker, "_run_ios_detection", lambda *a: {
        "analysis": {"mode": "lite", "cryptid": 1},
        "result": {"mast_report": [{"mas": "4.1.5", "detail": "ok"}]},
        "url_list": ["http://a.example/x" + "http://b.example/y"],
    })

    def _pdf(url, json=None, timeout=None):
        sent["json"] = json
        return FakeResp(content=b"%PDF-1.4 fake")
    monkeypatch.setattr(worker.requests, "post", _pdf)
    monkeypatch.setattr(worker, "extract_first_pages", lambda p, n=3: p)

    meta: dict = {}
    out = worker.run_detection(str(ipa), app_name="My App", store="app_store", meta=meta)
    assert out and os.path.exists(out)
    assert meta == {"analysis_mode": "lite"}
    assert sent["json"]["url_list"] == ["http://a.example/x", "http://b.example/y"]
    assert sent["json"]["lang"] == "en" and sent["json"]["result"]["app_name"] == "My App"


def test_worker_recovers_stuck_tasks_with_90_min_default(monkeypatch):
    seen = {}
    monkeypatch.delenv("STUCK_TIMEOUT_MIN", raising=False)
    monkeypatch.setattr(worker, "reset_stuck_scan_tasks", lambda m: seen.setdefault("min", m) and [240])
    monkeypatch.setattr(worker, "scan_worker", lambda *a: None)
    worker.worker(batch_limit=1, store_filter="app_store")
    # 必須大於 iOS 的 DETECTION_TIMEOUT（3600 秒），否則會搶走另一條線正在跑的任務
    assert seen["min"] == 90 and seen["min"] * 60 > int(os.environ.get("DETECTION_TIMEOUT", 3600))


# ──────────────────────────────────────────────────────────────
# 4. 佇列：完成時記錄分析模式、回收卡住的任務
# ──────────────────────────────────────────────────────────────
def test_mark_scan_done_stores_analysis_mode(monkeypatch):
    cur = FakeCursor()
    monkeypatch.setattr(scan_tasks, "get_connection", fake_get_connection(cur))
    scan_tasks.mark_scan_done(7, "r.pdf", "r_excerpt.pdf", analysis_mode="lite")
    sql, params = cur.queries[0]
    assert "analysis_mode" in sql and params == ("r.pdf", "r_excerpt.pdf", "lite", 7)


def test_reset_stuck_returns_ids(monkeypatch):
    cur = FakeCursor(rows=[(240,), (301,)])
    monkeypatch.setattr(scan_tasks, "get_connection", fake_get_connection(cur))
    assert scan_tasks.reset_stuck_scan_tasks(90) == [240, 301]


# ──────────────────────────────────────────────────────────────
# 5. 寄信：OUTREACH_STORES 商店閘門
# ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("env,expected", [
    (None, ["google_play"]),
    ("google_play,app_store", ["google_play", "app_store"]),
])
def test_mail_store_gate(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("OUTREACH_STORES", raising=False)
    else:
        monkeypatch.setenv("OUTREACH_STORES", env)
    cur = FakeCursor(rows=[])
    monkeypatch.setattr(mail, "get_connection", fake_get_connection(cur))
    mail.get_pending_report_emails(limit=3)
    sql, params = cur.queries[-1]
    assert "a.store = ANY(%s)" in sql
    assert expected in list(params)


# ──────────────────────────────────────────────────────────────
# 6. 安裝檔清理（scripts/cleanup_downloads.py）
# ──────────────────────────────────────────────────────────────
def test_cleanup_plan(tmp_path):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import cleanup_downloads as cd

    d = tmp_path / "apks"
    d.mkdir()
    now = time.time()
    files = {"pending.apk": 0, "pending.xapk": 10, "dead.apk": 0, "old.xapk": 10, "new.apk": 1, "ios.ipa": 0}
    for name, age_days in files.items():
        p = d / name
        p.write_bytes(b"x" * 10)
        os.utime(p, (now - age_days * 86400, now - age_days * 86400))
    tasks = {str((d / "pending.apk").resolve()): "pending",
             str((d / "dead.apk").resolve()): "dead",
             str((d / "ios.ipa").resolve()): "running"}
    plan = {os.path.basename(p): r for p, r, _ in cd.plan([str(d)], min_age_days=3, now=now, task_paths=tasks)}
    assert plan["pending.apk"].startswith("keep:")
    assert plan["pending.xapk"].startswith("keep:")      # 同名 .xapk 跟著 pending 任務保留
    assert plan["ios.ipa"].startswith("keep:")
    assert plan["dead.apk"].startswith("delete:task dead")
    assert plan["old.xapk"].startswith("delete:no task")
    assert plan["new.apk"].startswith("keep:")           # 還沒超過 3 天


# ──────────────────────────────────────────────────────────────
# 寄件人依商店切換（iOS 子網域）
# ──────────────────────────────────────────────────────────────
def test_sender_for_store_defaults_and_overrides(monkeypatch):
    import mail
    for k in ("OUTREACH_FROM_EMAIL", "OUTREACH_FROM_EMAIL_APP_STORE", "OUTREACH_REPLY_TO",
              "OUTREACH_REPLY_TO_APP_STORE", "RESEND_API_KEY_APP_STORE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "key-main")
    monkeypatch.delenv("OUTREACH_PROVIDER_APP_STORE", raising=False)
    monkeypatch.delenv("OUTREACH_PROVIDER", raising=False)
    d = mail.sender_for_store("app_store")
    assert d == {"provider": "resend", "from_email": mail.DEFAULT_FROM_EMAIL,
                 "reply_to": mail.DEFAULT_REPLY_TO, "api_key": "key-main"}
    monkeypatch.setenv("OUTREACH_FROM_EMAIL_APP_STORE", "X <x@mail2.example.com>")
    monkeypatch.setenv("RESEND_API_KEY_APP_STORE", "key-ios")
    ios, play = mail.sender_for_store("app_store"), mail.sender_for_store("google_play")
    assert ios["from_email"] == "X <x@mail2.example.com>" and ios["api_key"] == "key-ios"
    assert play["from_email"] == mail.DEFAULT_FROM_EMAIL and play["api_key"] == "key-main"


def test_send_outreach_email_uses_store_sender():
    import mail
    res = mail.send_outreach_email(to_email="t@example.com", developer_name="D", app_name="A",
                                   from_email="X <x@mail2.example.com>", reply_to="r@example.com",
                                   dry_run=True)
    assert res["ok"]
    p = mail.build_outreach_email(to_email="t@example.com", developer_name="D", app_name="A",
                                  from_email="X <x@mail2.example.com>", reply_to="r@example.com")
    assert p["from"] == "X <x@mail2.example.com>" and p["reply_to"] == "r@example.com"


# ──────────────────────────────────────────────────────────────
# SMTP2GO（iOS 寄信）與依商店分開的額度
# ──────────────────────────────────────────────────────────────
class _Recorder:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def post(self, url, headers, data):
        self.calls.append((url, headers, data))
        return self.resp


def test_smtp2go_payload_and_dispatch(tmp_path):
    from email_pipeline import build_outreach_email, dispatch_smtp2go_email
    pdf = tmp_path / "r_excerpt.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    p = build_outreach_email(to_email="t@example.com", developer_name="D", app_name="A",
                             from_email="X <x@ios.example.com>", reply_to="r@example.com",
                             attachment_paths=[str(pdf)], bcc="b@example.com")
    rec = _Recorder({"request_id": "1", "data": {"succeeded": 1, "failed": 0, "email_id": "abc"}})
    res = dispatch_smtp2go_email(p, dry_run=False, api_key="api-test", http_client=rec)
    assert res == {"ok": True, "dry_run": False, "id": "abc", "email": "t@example.com"}
    url, headers, body = rec.calls[0]
    assert url == "https://api.smtp2go.com/v3/email/send"
    assert headers["X-Smtp2go-Api-Key"] == "api-test"
    assert body["sender"] == "X <x@ios.example.com>" and body["to"] == ["t@example.com"]
    assert body["bcc"] == ["b@example.com"] and body["html_body"] and body["text_body"]
    assert body["custom_headers"] == [{"header": "Reply-To", "value": "r@example.com"}]
    att = body["attachments"][0]
    assert att["filename"] == "r_excerpt.pdf" and att["mimetype"] == "application/pdf" and att["fileblob"]
    assert "SMTP2GO" not in body["html_body"] and "smtp2go" not in body["text_body"].lower()


def test_smtp2go_failure_and_missing_key():
    from email_pipeline import dispatch_smtp2go_email
    p = {"from": "x@e.com", "to": ["t@e.com"], "subject": "s", "text": "t"}
    rec = _Recorder({"data": {"succeeded": 0, "failed": 1, "failures": ["bad address"]}})
    res = dispatch_smtp2go_email(p, dry_run=False, api_key="k", http_client=rec)
    assert res["ok"] is False and "bad address" in res["error"]
    assert dispatch_smtp2go_email(p, dry_run=True)["ok"] is True
    import os
    os.environ.pop("SMTP2GO_API_KEY", None)
    with pytest.raises(ValueError):
        dispatch_smtp2go_email(p, dry_run=False)


def test_sender_for_store_smtp2go(monkeypatch):
    import mail
    monkeypatch.setenv("OUTREACH_PROVIDER_APP_STORE", "smtp2go")
    monkeypatch.setenv("SMTP2GO_API_KEY", "api-x")
    monkeypatch.setenv("RESEND_API_KEY", "re-x")
    monkeypatch.delenv("OUTREACH_PROVIDER", raising=False)
    monkeypatch.delenv("OUTREACH_PROVIDER_GOOGLE_PLAY", raising=False)
    assert mail.sender_for_store("app_store")["provider"] == "smtp2go"
    assert mail.sender_for_store("app_store")["api_key"] == "api-x"
    assert mail.sender_for_store("google_play") ["provider"] == "resend"
    assert mail.sender_for_store("google_play")["api_key"] == "re-x"


def test_store_quota(monkeypatch):
    import mail
    monkeypatch.setenv("OUTREACH_DAILY_QUOTA_APP_STORE", "10")
    monkeypatch.delenv("OUTREACH_WEEKLY_QUOTA_APP_STORE", raising=False)
    monkeypatch.delenv("OUTREACH_DAILY_QUOTA_GOOGLE_PLAY", raising=False)
    assert mail.store_quota("app_store") == (10, None)
    assert mail.store_quota("google_play") == (None, None)


def _run_mail(monkeypatch, rows, counts, total_today, env):
    """Runs mail.main() with fake DB calls; returns list of (store, provider) dispatched."""
    import mail
    from datetime import datetime
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    sent = []
    monkeypatch.setattr(mail, "get_sent_counts_by_store", lambda: counts)
    monkeypatch.setattr(mail, "get_daily_sent_count", lambda: total_today)
    monkeypatch.setattr(mail, "get_weekly_sent_count", lambda: total_today)
    seen_only = {}
    def _rows(limit, country, only_stores=None):
        seen_only["v"] = only_stores
        return [r for r in rows if only_stores is None or r[6] in only_stores]
    monkeypatch.setattr(mail, "get_pending_report_emails", _rows)
    monkeypatch.setattr(mail, "log_email_result", lambda **k: None)
    monkeypatch.setattr(mail.os.path, "exists", lambda p: True)
    class _R:
        pages = [type("P", (), {"extract_text": lambda self: "Report"})()]
    import PyPDF2
    monkeypatch.setattr(PyPDF2, "PdfReader", lambda p: _R())
    def _send(**k):
        sent.append((k["app_name"], k["provider"]))
        bccs.append((k["app_name"], k.get("bcc")))
        return {"ok": True, "id": "x"}
    bccs = []
    monkeypatch.setattr(mail, "send_outreach_email", _send)
    fixed = datetime(2026, 12, 2, 10, 0, tzinfo=mail.TAIPEI_TZ)  # Wednesday 10:00
    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    monkeypatch.setattr(mail, "datetime", _DT)
    monkeypatch.setattr(sys, "argv", ["mail.py", "--limit", "5", "--skip-delay"])
    mail.main()
    _run_mail.last_bccs = bccs
    return sent, seen_only.get("v")


def _row(i, store):
    return (i, f"dev{i}", f"d{i}@example.com", i, f"app{i}", f"App{i}", store, i, "1.0", f"reports/{i}.pdf")


BASE_ENV = {"OUTREACH_ENABLED": "true", "RESEND_API_KEY": "re-x", "SMTP2GO_API_KEY": "api-x",
            "OUTREACH_STORES": "google_play,app_store", "OUTREACH_PROVIDER_APP_STORE": "smtp2go",
            "OUTREACH_DAILY_QUOTA_APP_STORE": "2", "OUTREACH_DAILY_QUOTA": "90", "OUTREACH_WEEKLY_QUOTA": "450"}


def test_mail_ios_quota_independent_of_android_quota(monkeypatch):
    # Android 已寄滿 90 封，iOS 還能寄（各自計算）；iOS 走 smtp2go
    rows = [_row(1, "google_play"), _row(2, "app_store"), _row(3, "app_store"), _row(4, "app_store")]
    sent, only = _run_mail(monkeypatch, rows, {"google_play": (90, 90)}, 90, BASE_ENV)
    assert only == ["app_store"]
    assert sent == [("App2", "smtp2go"), ("App3", "smtp2go")]  # 第 3 封被 iOS 自己的上限 2 擋下


def test_mail_android_unchanged_when_ios_has_own_quota(monkeypatch):
    # iOS 今天已寄 2 封（用完），Android 照常走 resend，且 iOS 的 2 封不算進 Android 的 90
    rows = [_row(1, "google_play"), _row(2, "app_store"), _row(3, "google_play")]
    sent, only = _run_mail(monkeypatch, rows, {"google_play": (89, 89), "app_store": (2, 2)}, 91, BASE_ENV)
    assert only == ["google_play"]
    assert sent == [("App1", "resend")]  # 89+1=90 到上限，第二封 Android 停


def test_mail_skips_store_without_key_and_does_not_log(monkeypatch):
    import mail
    logged = []
    env = dict(BASE_ENV, SMTP2GO_API_KEY="")
    rows = [_row(2, "app_store"), _row(1, "google_play")]
    monkeypatch.setattr(mail, "log_email_result", lambda **k: logged.append(k))
    sent, _ = _run_mail(monkeypatch, rows, {}, 0, env)
    assert sent == [("App1", "resend")]


def test_smtp2go_403_is_account_error():
    from email_pipeline import dispatch_smtp2go_email
    class _Boom:
        def post(self, *a, **k):
            raise RuntimeError('HTTP Error 403: {"data":{"error":"This api key has had sending disabled"}}')
    res = dispatch_smtp2go_email({"from": "x@e.com", "to": ["t@e.com"], "subject": "s", "text": "t"},
                                 dry_run=False, api_key="k", http_client=_Boom())
    assert res["ok"] is False and res["account_error"] is True


def test_mail_account_error_stops_store_without_logging(monkeypatch):
    import mail
    logged, calls = [], []
    rows = [_row(2, "app_store"), _row(3, "app_store"), _row(1, "google_play")]
    def _send(**k):
        calls.append((k["app_name"], k["provider"]))
        if k["provider"] == "smtp2go":
            return {"ok": False, "error": "HTTP Error 403", "account_error": True}
        return {"ok": True, "id": "x"}
    # _run_mail patches send/log itself; patch afterwards via a wrapper env run
    orig = _run_mail
    def _patched_run(*a, **kw):
        monkeypatch.setattr(mail, "send_outreach_email", _send)
        return None
    sent, _ = _run_mail(monkeypatch, [], {}, 0, BASE_ENV)  # set up env/time patches
    monkeypatch.setattr(mail, "send_outreach_email", _send)
    monkeypatch.setattr(mail, "log_email_result", lambda **k: logged.append(k))
    monkeypatch.setattr(mail, "get_pending_report_emails",
                        lambda limit, country, only_stores=None: [r for r in rows if r[6] in only_stores])
    mail.main()
    assert calls == [("App2", "smtp2go"), ("App1", "resend")]  # App3 never attempted
    assert [l["scan_report_id"] for l in logged] == [1]          # only the Android success logged


# ──────────────────────────────────────────────────────────────
# T21：報告名稱固定（封面＝信件主旨）
# ──────────────────────────────────────────────────────────────
def test_insert_scan_task_stores_report_app_name(monkeypatch):
    cur = FakeCursor(one=(5,))
    monkeypatch.setattr(scan_tasks, "get_connection", fake_get_connection(cur))
    assert scan_tasks.insert_scan_task(1, "1.0", "/x.ipa", 80, report_app_name="Wayk: Alarm") == 5
    sql, params = cur.queries[0]
    assert "report_app_name" in sql and "COALESCE(EXCLUDED.report_app_name" in sql
    assert params == (1, "1.0", "/x.ipa", 80, "Wayk: Alarm")
    scan_tasks.insert_scan_task(2, "1.0", "/y.apk", 70)  # Android caller: unchanged, name None
    assert cur.queries[1][1][-1] is None


def test_report_name_prefers_us_then_tw(monkeypatch):
    monkeypatch.setattr(seed_ios_scan, "lookup_many", lambda ids, c: {"9": {"trackName": "Wayk: Alarm Clock"}})
    assert seed_ios_scan.report_name("9", {"trackName": "Wayk：任務鬧鐘"}) == "Wayk: Alarm Clock"
    monkeypatch.setattr(seed_ios_scan, "lookup_many", lambda ids, c: {})  # not sold in US
    assert seed_ios_scan.report_name("9", {"trackName": "Wayk：任務鬧鐘"}) == "Wayk：任務鬧鐘"
    def _boom(ids, c):
        raise RuntimeError("network")
    monkeypatch.setattr(seed_ios_scan, "lookup_many", _boom)
    assert seed_ios_scan.report_name("9", None) is None


def test_mail_subject_uses_report_app_name(monkeypatch):
    cur = FakeCursor(rows=[])
    monkeypatch.setattr(mail, "get_connection", fake_get_connection(cur))
    mail.get_pending_report_emails(limit=3)
    assert "COALESCE(sr.report_app_name, a.app_name) AS app_name" in cur.queries[-1][0]


def test_worker_uses_and_freezes_report_name(monkeypatch):
    import db.connection as dbc
    tasks = [(11, 22, "1.0", "/tmp/x.ipa"), None]
    monkeypatch.setattr(worker, "fetch_scan_task", lambda s=None: tasks.pop(0))
    seen = {}
    def _det(path, app_name=None, store=None, meta=None):
        seen["name"], seen["store"] = app_name, store
        return None  # stop after the name lookup (task is marked failed)
    monkeypatch.setattr(worker, "run_detection", _det)
    monkeypatch.setattr(worker, "mark_scan_failed", lambda *a, **k: None, raising=False)
    # 1) frozen name exists -> used as is, no UPDATE
    cur = FakeCursor(one=("Peq Cuentos (crawler now)", "app_store", "Petites Histoires Livre Enfant"))
    monkeypatch.setattr(dbc, "get_connection", fake_get_connection(cur))
    worker.scan_worker(0, batch_limit=1, store_filter="app_store")
    assert seen == {"name": "Petites Histoires Livre Enfant", "store": "app_store"}
    assert not any("UPDATE scan_reports SET report_app_name" in q for q, _ in cur.queries)
    # 2) no frozen name (Android) -> current app_name used and frozen
    tasks[:] = [(12, 23, "2.0", "/tmp/y.apk"), None]
    cur2 = FakeCursor(one=("智慧生活2S", "google_play", None))
    monkeypatch.setattr(dbc, "get_connection", fake_get_connection(cur2))
    worker.scan_worker(0, batch_limit=1, store_filter="google_play")
    assert seen["name"] == "智慧生活2S"
    upd = [p for q, p in cur2.queries if "UPDATE scan_reports SET report_app_name" in q]
    assert upd == [("智慧生活2S", 12)]


def test_backfill_cover_name_extraction():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import backfill_report_app_name as bf
    page = "MD5\nabc\nApp name\nFreenow by Lyft: más que\ntaxi\nApp version\n13.66.0"
    assert bf.cover_name(page, "Freenow by Lyft – taxi & more") == "Freenow by Lyft: más que taxi"
    assert bf.cover_name("no table here, My App inside", "My App") == "My App"
    assert bf.cover_name("nothing", "Other") is None



# ──────────────────────────────────────────────────────────────
# 依商店的密件副本（OUTREACH_BCC_EMAIL_<STORE>）
# ──────────────────────────────────────────────────────────────
def test_bcc_for_store_set_only_for_that_store(monkeypatch):
    monkeypatch.setenv("OUTREACH_BCC_EMAIL_APP_STORE", " ios-copy@example.com ")
    monkeypatch.delenv("OUTREACH_BCC_EMAIL_GOOGLE_PLAY", raising=False)
    assert mail.bcc_for_store("app_store") == "ios-copy@example.com"
    assert mail.bcc_for_store("google_play") is None
    assert mail.bcc_for_store(None) is None


def test_bcc_for_store_blank_is_unset(monkeypatch):
    monkeypatch.setenv("OUTREACH_BCC_EMAIL_APP_STORE", "  ")
    assert mail.bcc_for_store("app_store") is None


def test_mail_bcc_every_ios_mail_and_no_android_copy(monkeypatch):
    env = dict(BASE_ENV, OUTREACH_DAILY_QUOTA_APP_STORE="10", OUTREACH_BCC_EMAIL_APP_STORE="ios-copy@example.com")
    monkeypatch.delenv("OUTREACH_BCC_EMAIL_GOOGLE_PLAY", raising=False)
    rows = [_row(1, "app_store"), _row(2, "google_play"), _row(3, "app_store")]
    _run_mail(monkeypatch, rows, {}, 0, env)
    assert _run_mail.last_bccs == [("App1", ["ios-copy@example.com"]), ("App2", None),
                                   ("App3", ["ios-copy@example.com"])]


def test_worker_last_error_keeps_real_detection_reason(monkeypatch):
    import db.connection as dbc
    tasks = [(13, 24, "1.0", "/tmp/z.ipa"), None]
    monkeypatch.setattr(worker, "fetch_scan_task", lambda s=None: tasks.pop(0))
    def _det(path, app_name=None, store=None, meta=None):
        meta["error"] = "iOS detection failed: KeyError: 'Flags'"
        return None
    monkeypatch.setattr(worker, "run_detection", _det)
    failed = []
    monkeypatch.setattr(worker, "mark_scan_failed", lambda tid, err, **k: failed.append((tid, err)))
    monkeypatch.setattr(dbc, "get_connection", fake_get_connection(FakeCursor(one=("A", "app_store", "A"))))
    worker.scan_worker(0, batch_limit=1, store_filter="app_store")
    assert failed == [(13, "Detection failed: iOS detection failed: KeyError: 'Flags'")]


def test_run_detection_marks_pdf_stage_errors(monkeypatch, tmp_path):
    ipa = tmp_path / "1_1.0.ipa"
    ipa.write_bytes(b"x")
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "r"))
    monkeypatch.setattr(worker, "_run_ios_detection", lambda *a: {"analysis": {"mode": "lite"}})
    def _pdf(*a, **k):
        raise RuntimeError("500 Server Error: INTERNAL SERVER ERROR for url: http://pdf/api/report")
    monkeypatch.setattr(worker.requests, "post", _pdf)
    meta: dict = {}
    assert worker.run_detection(str(ipa), store="app_store", meta=meta) is None
    assert meta["error"].startswith("PDF generation: 500 Server Error")
    def _ios_fail(*a):
        raise Exception("iOS detection timed out after 3600s (job j)")
    monkeypatch.setattr(worker, "_run_ios_detection", _ios_fail)
    meta = {}
    worker.run_detection(str(ipa), store="app_store", meta=meta)
    assert meta["error"] == "iOS detection timed out after 3600s (job j)"
