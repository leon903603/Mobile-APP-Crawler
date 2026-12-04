#!/usr/bin/env python3
"""
Backfill scan_reports.report_app_name (T21) from the name actually printed on each PDF cover,
so the mail subject matches the attached report even after the crawler renames apps.app_name.

  python scripts/backfill_report_app_name.py            # dry run: show what would be written
  python scripts/backfill_report_app_name.py --apply    # write it

Only rows with status='done', a report PDF and report_app_name IS NULL are touched.
"""
from __future__ import annotations

import argparse
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import config  # noqa: F401,E402  (loads .env)
from db.connection import get_connection  # noqa: E402

COVER_NAME = re.compile(r"App name\s*\n(.*?)\n\s*App version", re.S)


def cover_name(first_page_text: str, current_name: str | None = None) -> str | None:
    """Name between the 'App name' and 'App version' rows of the cover table."""
    m = COVER_NAME.search(first_page_text or "")
    if m:
        name = " ".join(m.group(1).split())
        if name:
            return name
    if current_name and current_name in (first_page_text or ""):
        return current_name
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    from PyPDF2 import PdfReader

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT sr.id, a.store, a.app_name, sr.report_path
            FROM scan_reports sr JOIN apps a ON a.id = sr.app_db_id
            WHERE sr.status = 'done' AND sr.report_path IS NOT NULL AND sr.report_app_name IS NULL
            ORDER BY sr.id
        """)
        rows = cur.fetchall()
        done = differ = missing = 0
        for sid, store, current, rpath in rows:
            path = rpath if os.path.isabs(rpath) else os.path.join(_ROOT, rpath)
            if not os.path.exists(path):
                missing += 1
                print(f"  [MISSING] #{sid} {store} {path}")
                continue
            try:
                name = cover_name(PdfReader(path).pages[0].extract_text() or "", current)
            except Exception as e:
                print(f"  [ERROR] #{sid} {store}: {e}")
                continue
            if not name:
                print(f"  [NO-NAME] #{sid} {store} cover name not found")
                continue
            if name != current:
                differ += 1
                print(f"  [DIFF] #{sid} {store}: cover='{name}' | apps.app_name now='{current}'")
            if args.apply:
                cur.execute("UPDATE scan_reports SET report_app_name = %s "
                            "WHERE id = %s AND report_app_name IS NULL", (name, sid))
            done += 1
        if args.apply:
            conn.commit()
    print(f"[SUMMARY] {'written' if args.apply else 'would write'}={done} "
          f"(cover differs from current apps.app_name: {differ}) missing_pdf={missing} rows={len(rows)}")


if __name__ == "__main__":
    main()
