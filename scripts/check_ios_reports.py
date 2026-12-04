#!/usr/bin/env python3
"""
iOS（App Store）報告寄出前的自動檢查。對每一份 status='done' 的 App Store 報告檢查：

  files      完整 PDF 與摘要 PDF 都存在；摘要 2–3 頁
  english    全文沒有中日韓文字（App 名稱本身除外）
  whitelabel 沒有 MAS- / R.O.C. / mas.owasp.org / 檢測報告 / 工業局 / Basic Information Security Testing Standard
  name       封面（第 1 頁）有報告名稱（scan_reports.report_app_name，沒有才用 apps.app_name）
  lite       analysis_mode='lite' 時，沒有出現 IS-Lab019 / 033 / 034 / 036（加密時不可信的 4 條）
  excerpt    摘要第 2 頁之後有實際的規則結果（不是只有封面和目錄）

全部通過的報告仍然要人工看過 PDF（未通過項目是否因加密而誤判），這支程式只擋掉明顯的問題。

  venv/bin/python scripts/check_ios_reports.py            # 檢查全部
  venv/bin/python scripts/check_ios_reports.py --id 301   # 只檢查某幾筆 scan_reports.id
結束代碼：全部通過 0，有任何一份不通過 1。
"""
from __future__ import annotations

import argparse
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from config import load_env  # noqa: E402
load_env()
from db.connection import get_connection  # noqa: E402

CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
FORBIDDEN = ["MAS-", "R.O.C", "mas.owasp.org", "檢測報告", "工業局", "Basic Information Security Testing Standard"]
LITE_SKIPPED = ["IS-Lab019", "IS-Lab033", "IS-Lab034", "IS-Lab036"]
RULE_RESULT = re.compile(r"(✓\s*Passed|✗\s*Failed)")
RULE_ID = re.compile(r"IS-Lab\d{3}")


def _abs(p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(_ROOT, p)


def _pages_text(path: str) -> list[str]:
    try:
        from PyPDF2 import PdfReader
    except ImportError:  # pragma: no cover
        from pypdf import PdfReader
    return [(pg.extract_text() or "") for pg in PdfReader(path).pages]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def check_report(app_name: str, report_path: str | None, excerpt_path: str | None,
                 analysis_mode: str | None) -> tuple[dict[str, str], dict]:
    """回傳 ({檢查項目: '' 表示通過 / 否則為原因}, 統計資料)。"""
    res: dict[str, str] = {}
    stats: dict = {}
    rp, ep = _abs(report_path or ""), _abs(excerpt_path or "")
    if not report_path or not os.path.exists(rp) or not excerpt_path or not os.path.exists(ep):
        res["files"] = "report or excerpt PDF missing"
        return res, stats

    full = _pages_text(rp)
    exc = _pages_text(ep)
    text = "\n".join(full)
    stats.update(pages=len(full), excerpt_pages=len(exc), rules=len(set(RULE_ID.findall(text))),
                 failed=len(re.findall(r"✗\s*Failed", text)))

    res["files"] = "" if 2 <= len(exc) <= 3 else f"excerpt has {len(exc)} pages"

    without_name = text.replace(app_name or "", "")
    cjk = CJK.findall(without_name)
    res["english"] = "" if not cjk else f"{len(cjk)} CJK chars, e.g. {''.join(cjk[:8])}"

    hits = [w for w in FORBIDDEN if w in text]
    res["whitelabel"] = "" if not hits else "found " + ", ".join(hits)

    res["name"] = "" if app_name and _norm(app_name) in _norm(full[0] if full else "") \
        else f"cover does not show app name '{app_name}'"

    if analysis_mode == "lite":
        bad = [r for r in LITE_SKIPPED if r in text]
        res["lite"] = "" if not bad else "lite report still lists " + ", ".join(bad)
    else:
        res["lite"] = "" if analysis_mode else "analysis_mode is NULL (run before 12/01?)"

    later = "\n".join(exc[1:])
    res["excerpt"] = "" if RULE_RESULT.search(later) else "excerpt pages 2+ have no rule result"
    return res, stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Automatic pre-mail checks for iOS (App Store) reports")
    ap.add_argument("--id", type=int, action="append", default=[], help="Only these scan_reports ids")
    args = ap.parse_args()

    sql = """
        SELECT sr.id, a.app_id, COALESCE(sr.report_app_name, a.app_name), sr.version, sr.report_path, sr.excerpt_path, sr.analysis_mode
        FROM scan_reports sr JOIN apps a ON a.id = sr.app_db_id
        WHERE a.store = 'app_store' AND sr.status = 'done'
    """
    params: tuple = ()
    if args.id:
        sql += " AND sr.id = ANY(%s)"
        params = (args.id,)
    sql += " ORDER BY sr.id"
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    if not rows:
        print("No done App Store reports.")
        return 0

    n_fail = 0
    print(f"{'id':>5} {'trackId':>11}  {'mode':<5} {'pages':>5} {'exc':>3} {'rules':>5} {'fail':>4}  result  app")
    for sid, track, name, ver, rpath, epath, mode in rows:
        res, st = check_report(name, rpath, epath, mode)
        problems = {k: v for k, v in res.items() if v}
        ok = not problems
        n_fail += 0 if ok else 1
        print(f"{sid:>5} {track:>11}  {(mode or '-'):<5} {st.get('pages', '-'):>5} {st.get('excerpt_pages', '-'):>3} "
              f"{st.get('rules', '-'):>5} {st.get('failed', '-'):>4}  {'PASS' if ok else 'FAIL':<6}  {name} {ver}")
        for k, v in problems.items():
            print(f"{'':>26}- {k}: {v}")
        if ok:
            print(f"{'':>26}  {rpath}")
    print(f"\n{len(rows) - n_fail}/{len(rows)} passed automatic checks. Passed reports still need a human look at the PDF.")
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
