#!/usr/bin/env python3
"""
Seed iOS Scan (App Store counterpart of seed_priority_scan.py)

  1. Keep the App Store part of the scan_reports queue at --target-queue pending tasks.
  2. Pick candidates from our own DB (no App Store search needed): App Store apps whose
     developer has a real email, mid-market popularity (ratings_count band), never scanned
     / queued / skipped, developer not emailed in the last 14 days. One app per developer.
  3. iTunes lookup in the Apple ID's storefront (--country): must be sold there, free,
     below --max-size-mb, ratings in THAT storefront within the band (apps.ratings_count comes
     from whatever storefront the crawler saw last), and not a game unless --include-games.
     Gives version + bundleId (columns we no longer store).
  4. ipatool download --purchase -> check FairPlay cryptid -> insert_scan_task().
     The scanner worker then routes store='app_store' tasks to islab53 /analyze_ipa.

Apps that fail lookup checks are recorded once as scan_reports(status='skipped',
version='-') so they are not looked up again every day.

Emailing is NOT part of this script; mail.py only mails stores listed in OUTREACH_STORES.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time

import config  # noqa: F401  (loads .env)
from crawlers.app_store_ipa import (IpatoolAccountActionError, IpatoolAuthError, IpatoolError,
                                    auth_info, download_ipa, ipa_cryptid, lookup,
                                    lookup_many)
from db.connection import get_connection
from db.scan_tasks import insert_scan_task

STORE = "app_store"


def pending_ios_count() -> int:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM scan_reports sr JOIN apps a ON a.id = sr.app_db_id
            WHERE sr.status = 'pending' AND a.store = %s
        """, (STORE,))
        return cur.fetchone()[0]


def pick_candidates(limit: int, min_ratings: int, max_ratings: int) -> list[tuple]:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT a.id, a.app_id, a.app_name, a.ratings_count, d.email
            FROM apps a
            JOIN developers d ON d.id = a.developer_id
            WHERE a.store = %s
              AND d.email IS NOT NULL AND d.email NOT IN ('', 'not_found')
              AND a.ratings_count BETWEEN %s AND %s
              AND NOT EXISTS (SELECT 1 FROM scan_reports sr WHERE sr.app_db_id = a.id)
              AND NOT EXISTS (
                  SELECT 1 FROM email_log el
                  WHERE el.email = d.email AND el.status = 'sent'
                    AND el.sent_at > NOW() - INTERVAL '14 days')
            ORDER BY random()
            LIMIT %s
        """, (STORE, min_ratings, max_ratings, limit))
        rows = cur.fetchall()
    seen, out = set(), []
    for r in rows:  # one app per developer per run
        if r[4] not in seen:
            seen.add(r[4])
            out.append(r)
    return out


def get_apps_by_track_id(track_ids: list[str]) -> list[tuple]:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT a.id, a.app_id, a.app_name, a.ratings_count, d.email
            FROM apps a LEFT JOIN developers d ON d.id = a.developer_id
            WHERE a.store = %s AND a.app_id = ANY(%s)
        """, (STORE, track_ids))
        return cur.fetchall()


def record_skip(app_db_id: int, reason: str):
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO scan_reports (app_db_id, version, status, last_error)
            VALUES (%s, '-', 'skipped', %s)
            ON CONFLICT (app_db_id, version) DO UPDATE SET last_error = EXCLUDED.last_error,
                                                           updated_at = NOW()
        """, (app_db_id, reason))
        conn.commit()


def calculate_priority(ratings_count: int) -> int:
    """50-100, same scale as the Android seeder (popularity bracket + 20 for a mailable developer)."""
    score = 70  # 50 base + 20: every candidate has a real email
    if ratings_count >= 5_000:
        score += 30
    elif ratings_count >= 1_000:
        score += 20
    elif ratings_count >= 100:
        score += 10
    return min(100, score)


GAMES_GENRE_ID = "6014"


def is_game(info: dict) -> bool:
    return (info.get("primaryGenreName") == "Games" or str(info.get("primaryGenreId")) == GAMES_GENRE_ID
            or GAMES_GENRE_ID in [str(g) for g in info.get("genreIds") or []])


def check_listing(info: dict | None, max_size_mb: int, country: str,
                  min_ratings: int | None = None, max_ratings: int | None = None,
                  exclude_games: bool = False) -> str | None:
    """Returns a skip reason, or None if the app can be downloaded.
    min/max_ratings (optional) are checked against this storefront's userRatingCount."""
    if not info:
        return f"not_in_{country}"
    if float(info.get("price") or 0) > 0:
        return f"paid ({info.get('formattedPrice')})"
    size_mb = int(info.get("fileSizeBytes") or 0) / 1_048_576
    if size_mb > max_size_mb:
        return f"too_large ({size_mb:.0f} MB)"
    if not info.get("version"):
        return "no_version"
    if exclude_games and is_game(info):
        return "game"
    if min_ratings is not None:
        rc = int(info.get("userRatingCount") or 0)
        if rc < min_ratings or (max_ratings is not None and rc > max_ratings):
            return f"ratings_{country} {rc} outside {min_ratings}-{max_ratings}"
    return None


def report_name(track_id, tw_info: dict | None) -> str | None:
    """Name frozen on the report (PDF cover + mail subject). The US storefront name is usually the
    developer's primary (English) name; TW names are often localised to Chinese. Falls back to TW."""
    try:
        us = lookup_many([track_id], "us").get(str(track_id)) or {}
    except Exception:
        us = {}
    return (us.get("trackName") or (tw_info or {}).get("trackName") or "").strip() or None


def main():
    ap = argparse.ArgumentParser(description="Download free App Store IPAs and queue them for iOS static analysis")
    ap.add_argument("--country", default=os.environ.get("IPATOOL_COUNTRY", "tw"),
                    help="Storefront of the Apple ID used by ipatool (default: tw)")
    ap.add_argument("--target-queue", type=int, default=10, help="Pending App Store scan tasks to keep (default 10)")
    ap.add_argument("--max-downloads", type=int, default=25, help="Hard cap of downloads per run (default 25)")
    ap.add_argument("--min-ratings", type=int, default=100)
    ap.add_argument("--max-ratings", type=int, default=20_000)
    ap.add_argument("--max-size-mb", type=int, default=500)
    ap.add_argument("--pool-factor", type=int, default=15,
                    help="Candidates looked up per needed download (default 15: ~20%% pass the storefront checks)")
    ap.add_argument("--ratings-source", choices=["storefront", "db"], default="storefront",
                    help="Rating band checked against the --country storefront (default) or only apps.ratings_count")
    ap.add_argument("--include-games", action="store_true", help="Also download games (excluded by default)")
    ap.add_argument("--delay-min", type=int, default=30, help="Min seconds between downloads")
    ap.add_argument("--delay-max", type=int, default=90, help="Max seconds between downloads")
    ap.add_argument("--app-id", action="append", default=[],
                    help="Force specific App Store trackId(s); bypasses selection filters (testing)")
    ap.add_argument("--priority", type=int, default=None, help="Force a static priority")
    ap.add_argument("--dry-run", action="store_true", help="Lookup only: no download, no DB writes")
    args = ap.parse_args()

    print("=" * 65)
    print(" [iOS SEEDER] App Store IPA download -> scan_reports")
    print(f" Storefront: {args.country} | ratings {args.min_ratings:,}-{args.max_ratings:,} ({args.ratings_source}) | "
          f"games {'in' if args.include_games else 'ex'}cluded | max {args.max_size_mb} MB | "
          f"{'DRY RUN' if args.dry_run else 'LIVE'}")
    print("=" * 65)

    if not args.dry_run:
        try:
            acct = auth_info()
            em = acct.get("email", "?")
            print(f"[*] ipatool session OK ({em[:2]}***@{em.split('@')[-1]})")
        except IpatoolAuthError as e:
            print(f"[AUTH] ipatool is not logged in or the session expired: {e}")
            print("       Run scripts/ipatool_login.sh on islab120 (needs Apple ID password + 2FA code).")
            sys.exit(2)

    if args.app_id:
        candidates = get_apps_by_track_id(args.app_id)
        missing = set(args.app_id) - {c[1] for c in candidates}
        for m in missing:
            print(f"[WARN] trackId {m} is not in apps (store=app_store); skipped")
        needed = len(candidates)
    else:
        pending = pending_ios_count()
        needed = min(args.max_downloads, max(0, args.target_queue - pending))
        print(f"[*] Pending App Store scan tasks: {pending}/{args.target_queue} -> need {needed}")
        if needed == 0 and not args.dry_run:
            print("[✓] Queue already full.")
            return
        needed = needed or 5  # dry run with a full queue: still show a sample
        candidates = pick_candidates(needed * args.pool_factor, args.min_ratings, args.max_ratings)
        print(f"[*] Candidates from DB: {len(candidates)}")

    # One batch request instead of one lookup per candidate; fall back to single lookups on error.
    infos = None
    if candidates:
        try:
            infos = lookup_many([c[1] for c in candidates], args.country)
        except Exception as e:
            print(f"[WARN] Batch lookup failed ({e}); falling back to one lookup per app")

    forced = bool(args.app_id)
    storefront_filters = {} if forced else {
        "min_ratings": args.min_ratings if args.ratings_source == "storefront" else None,
        "max_ratings": args.max_ratings if args.ratings_source == "storefront" else None,
        "exclude_games": not args.include_games,
    }
    queued = skipped = failed = 0
    skip_reasons: dict[str, int] = {}
    for app_db_id, track_id, name, ratings, email in candidates:
        if queued >= needed:
            break
        try:
            info = infos.get(str(track_id)) if infos is not None else lookup(track_id, args.country)
        except Exception as e:
            print(f"  [LOOKUP-ERR] {name} ({track_id}): {e}")
            failed += 1
            continue

        reason = check_listing(info, args.max_size_mb, args.country, **storefront_filters)
        if reason:
            print(f"  [SKIP] {name} ({track_id}): {reason}")
            skipped += 1
            key = reason.split(" ")[0]
            skip_reasons[key] = skip_reasons.get(key, 0) + 1
            if not args.dry_run and not args.app_id:
                record_skip(app_db_id, reason)
            continue

        version = info["version"]
        size_mb = int(info.get("fileSizeBytes") or 0) / 1_048_576
        print(f"  [OK] {name} ({track_id}) v{version} | {info.get('bundleId')} | {size_mb:.0f} MB | "
              f"ratings(db)={ratings} ratings({args.country})={info.get('userRatingCount')}")
        if args.dry_run:
            queued += 1
            continue

        if queued > 0 and not args.app_id:
            delay = random.randint(args.delay_min, args.delay_max)
            print(f"       [THROTTLE] sleeping {delay}s")
            time.sleep(delay)

        try:
            t0 = time.time()
            path = download_ipa(track_id, version)
            cid = ipa_cryptid(path)
            mb = os.path.getsize(path) / 1_048_576
            print(f"       [DOWNLOAD] {path} ({mb:.0f} MB, {time.time() - t0:.0f}s) cryptid={cid}"
                  f" -> {'encrypted, lite analysis' if cid else 'not encrypted, full analysis'}")
        except IpatoolAuthError as e:
            print(f"[AUTH] Session rejected while downloading: {e}")
            print("       Stopping. Run scripts/ipatool_login.sh on islab120, then rerun.")
            sys.exit(2)
        except IpatoolAccountActionError as e:
            print(f"[ACCOUNT] {e}")
            print("       Stopping: every download would fail the same way until this is done.")
            sys.exit(3)
        except IpatoolError as e:
            print(f"       [DOWNLOAD-FAIL] {e}")
            failed += 1
            continue

        rank_ratings = (ratings or 0) if args.ratings_source == "db" else int(info.get("userRatingCount") or 0)
        priority = args.priority if args.priority is not None else calculate_priority(rank_ratings)
        rname = report_name(track_id, info)
        task_id = insert_scan_task(app_db_id=app_db_id, version=version, apk_path=path, priority=priority,
                                   report_app_name=rname)
        print(f"       [QUEUED] scan_reports #{task_id} (priority {priority}) report name: {rname or name}")
        queued += 1

    print("=" * 65)
    print(f" [SUMMARY] {'would queue' if args.dry_run else 'queued'}={queued} skipped={skipped} failed={failed}")
    if skip_reasons:
        print("           skip reasons: " + ", ".join(f"{k}={v}" for k, v in sorted(skip_reasons.items())))
    print("=" * 65)


if __name__ == "__main__":
    main()
