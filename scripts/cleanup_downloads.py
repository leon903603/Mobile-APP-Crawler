#!/usr/bin/env python3
"""
清理 downloads/apks 與 downloads/ipas 裡用不到的安裝檔。

worker 只有在檢測成功時才會刪掉安裝檔，失敗（dead）、被略過或從沒被領到的 APK／IPA 會一直留著。
這支程式依 scan_reports 判斷每個檔案還需不需要：

  保留：對應的任務是 pending / running（同名的 .xapk 也一起保留，seeder 會從它解出 .apk）
  刪除：對應的任務是 dead / skipped / done
  刪除：沒有任何任務對應，而且超過 --min-age-days 天（預設 3 天）沒動過
  保留：沒有任務對應、但還很新的檔案（seeder 可能正在下載或剛排進佇列）

預設只列出清單（dry-run），加 --apply 才真的刪除。

  venv/bin/python scripts/cleanup_downloads.py              # 只看會刪哪些
  venv/bin/python scripts/cleanup_downloads.py --verbose    # 逐檔列出
  venv/bin/python scripts/cleanup_downloads.py --apply      # 真的刪
"""
from __future__ import annotations

import argparse
import os
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from config import load_env  # noqa: E402
load_env()
from db.connection import get_connection  # noqa: E402

KEEP_STATUSES = {"pending", "running"}
DELETE_STATUSES = {"dead", "skipped", "done"}


def _abs(path: str) -> str:
    return os.path.realpath(path if os.path.isabs(path) else os.path.join(_ROOT, path))


def _stem(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def load_task_paths() -> dict[str, str]:
    """{absolute apk_path: status}；同一個檔案有多筆任務時，pending/running 優先。"""
    out: dict[str, str] = {}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT apk_path, status FROM scan_reports WHERE apk_path IS NOT NULL AND apk_path <> ''")
            for apk_path, status in cur.fetchall():
                p = _abs(apk_path)
                if out.get(p) in KEEP_STATUSES:
                    continue
                out[p] = status
    return out


def _size(path: str) -> int:
    if os.path.isdir(path):
        total = 0
        for dp, _, fns in os.walk(path):
            for fn in fns:
                try:
                    total += os.path.getsize(os.path.join(dp, fn))
                except OSError:
                    pass
        return total
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def plan(dirs: list[str], min_age_days: float, now: float | None = None,
         task_paths: dict[str, str] | None = None) -> list[tuple[str, str, int]]:
    """回傳 [(path, reason, bytes)]，reason 以 'keep:' 或 'delete:' 開頭。"""
    now = now or time.time()
    task_paths = load_task_paths() if task_paths is None else task_paths
    keep_stems = {_stem(p) for p, s in task_paths.items() if s in KEEP_STATUSES}
    result = []
    for d in dirs:
        d_abs = _abs(d)
        if not os.path.isdir(d_abs):
            continue
        for name in sorted(os.listdir(d_abs)):
            p = os.path.realpath(os.path.join(d_abs, name))
            status = task_paths.get(p)
            age_days = (now - os.path.getmtime(p)) / 86400
            if status in KEEP_STATUSES or _stem(p) in keep_stems:
                reason = f"keep:task {status or 'pending (same name)'}"
            elif status in DELETE_STATUSES:
                reason = f"delete:task {status}"
            elif status is None and age_days >= min_age_days:
                reason = f"delete:no task, {age_days:.0f} days old"
            else:
                reason = f"keep:{'no task (recent)' if status is None else 'task ' + status}"
            result.append((p, reason, _size(p)))
    return result


def _remove(path: str) -> None:
    if os.path.isdir(path):
        import shutil
        shutil.rmtree(path)
    else:
        os.remove(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Remove APK/IPA files that no pending/running scan task needs")
    ap.add_argument("--apply", action="store_true", help="Actually delete (default: dry-run list only)")
    ap.add_argument("--min-age-days", type=float, default=float(os.environ.get("CLEANUP_MIN_AGE_DAYS", 3)),
                    help="Untracked files younger than this are kept (default 3)")
    ap.add_argument("--verbose", action="store_true", help="List every file")
    args = ap.parse_args()

    dirs = [os.environ.get("APK_DIR", "downloads/apks"), os.environ.get("IPA_DIR", "downloads/ipas")]
    rows = plan(dirs, args.min_age_days)

    summary: dict[str, list[int]] = {}
    for path, reason, size in rows:
        summary.setdefault(reason.split(",")[0], [0, 0])
        summary[reason.split(",")[0]][0] += 1
        summary[reason.split(",")[0]][1] += size
        if args.verbose:
            print(f"{reason:<40} {size / 1e6:>9.1f} MB  {os.path.relpath(path, _ROOT)}")

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] cleanup_downloads {mode} (min_age_days={args.min_age_days})")
    for reason, (n, size) in sorted(summary.items()):
        print(f"  {reason:<38} {n:>5} files  {size / 1e9:>7.2f} GB")

    to_delete = [(p, s) for p, r, s in rows if r.startswith("delete:")]
    total = sum(s for _, s in to_delete)
    if not args.apply:
        print(f"  -> would delete {len(to_delete)} files, {total / 1e9:.2f} GB (run with --apply to delete)")
        return 0

    freed, failed = 0, 0
    for p, s in to_delete:
        try:
            _remove(p)
            freed += s
        except OSError as e:
            failed += 1
            print(f"  [WARN] cannot delete {p}: {e}")
    print(f"  -> deleted {len(to_delete) - failed} files, freed {freed / 1e9:.2f} GB, {failed} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
