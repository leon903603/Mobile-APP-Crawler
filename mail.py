from __future__ import annotations

import os
import sys
import time
import argparse
from datetime import datetime
from zoneinfo import ZoneInfo

from db.connection import get_connection
import config  # Ensure environment variables are loaded via config.load_env()

from email_pipeline import (
    can_dispatch_email,
    get_random_throttle_delay,
    build_outreach_email,
    dispatch_outreach_email,
    dispatch_smtp2go_email,
    DEFAULT_FROM_EMAIL,
    DEFAULT_REPLY_TO,
    OPT_OUT_STATEMENT,
)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")


# ──────────────────────────────────────────────
# Daily sent count query from DB (Timezone-Aware)
# ──────────────────────────────────────────────
def get_daily_sent_count() -> int:
    """
    Returns the total number of emails dispatched today (status = 'sent')
    aligned to the local Asia/Taipei calendar date.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*)
                FROM email_log
                WHERE status = 'sent'
                  AND (sent_at AT TIME ZONE 'Asia/Taipei')::date = (NOW() AT TIME ZONE 'Asia/Taipei')::date;
            """)
            row = cur.fetchone()
            return row[0] if row else 0


# ──────────────────────────────────────────────
# Weekly sent count query from DB (Calendar Week)
# ──────────────────────────────────────────────
def get_weekly_sent_count() -> int:
    """
    Returns the total number of emails dispatched in the current calendar week (status = 'sent')
    aligned to Monday 00:00 Asia/Taipei.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*)
                FROM email_log
                WHERE status = 'sent'
                  AND date_trunc('week', sent_at AT TIME ZONE 'Asia/Taipei')
                    = date_trunc('week', NOW() AT TIME ZONE 'Asia/Taipei');
            """)
            row = cur.fetchone()
            return row[0] if row else 0


# ──────────────────────────────────────────────
# Per-store sent counts (today / this calendar week, Asia/Taipei)
# ──────────────────────────────────────────────
def get_sent_counts_by_store() -> dict:
    """Returns {store: (today, this_week)} for status='sent' emails."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.store,
                       COUNT(*) FILTER (WHERE (el.sent_at AT TIME ZONE 'Asia/Taipei')::date
                                             = (NOW() AT TIME ZONE 'Asia/Taipei')::date),
                       COUNT(*) FILTER (WHERE date_trunc('week', el.sent_at AT TIME ZONE 'Asia/Taipei')
                                             = date_trunc('week', NOW() AT TIME ZONE 'Asia/Taipei'))
                FROM email_log el
                JOIN scan_reports sr ON sr.id = el.scan_report_id
                JOIN apps a ON a.id = sr.app_db_id
                WHERE el.status = 'sent'
                GROUP BY a.store
            """)
            return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


def store_quota(store: str | None) -> tuple:
    """(daily, weekly) own quota for a store from OUTREACH_DAILY_QUOTA_<STORE> /
    OUTREACH_WEEKLY_QUOTA_<STORE>; (None, None) means it shares the global quota."""
    suffix = (store or "").strip().upper()
    def num(name):
        v = os.environ.get(f"{name}_{suffix}") if suffix else None
        return int(v) if v not in (None, "") else None
    return num("OUTREACH_DAILY_QUOTA"), num("OUTREACH_WEEKLY_QUOTA")


def enabled_outreach_stores() -> list[str]:
    """Stores whose reports may be mailed (OUTREACH_STORES, default google_play only)."""
    return [s.strip() for s in os.environ.get("OUTREACH_STORES", "google_play").split(",") if s.strip()]


# ──────────────────────────────────────────────
# Fetch scan reports ready for emailing from DB
# ──────────────────────────────────────────────
def get_pending_report_emails(limit: int = 12, country: str = None,
                              only_stores: list[str] | None = None) -> list[tuple]:
    """
    Fetch done scan reports ordered by PRIORITY DESC, strictly enforcing:
    1. Permanent Deduplication: That specific app (a.id) has NEVER had a 'sent' email before.
    2. Developer Cooldown: The developer has not received an email in the last 14 days.
    3. Failure Backoff: The developer email has not failed sending in the last 7 days.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            query = """
                SELECT
                    d.id            AS developer_id,
                    d.name          AS developer_name,
                    d.email         AS developer_email,
                    a.id            AS app_db_id,
                    a.app_id        AS app_id,
                    COALESCE(sr.report_app_name, a.app_name) AS app_name,  -- name on the PDF cover
                    a.store         AS store,
                    sr.id           AS scan_report_id,
                    sr.version      AS version,
                    sr.excerpt_path AS excerpt_path
                FROM scan_reports sr
                JOIN apps a ON sr.app_db_id = a.id
                JOIN developers d ON a.developer_id = d.id
                WHERE d.email IS NOT NULL
                  AND d.email <> 'not_found'
                  AND d.email <> ''
                  AND sr.status = 'done'
                  AND sr.excerpt_path IS NOT NULL
                  -- Rule 1: Permanent deduplication for this App
                  AND NOT EXISTS (
                      SELECT 1
                      FROM email_log el
                      JOIN scan_reports sr2 ON el.scan_report_id = sr2.id
                      WHERE sr2.app_db_id = a.id
                        AND el.status = 'sent'
                  )
                  -- Rule 2: Developer 14-day cooldown
                  AND NOT EXISTS (
                      SELECT 1
                      FROM email_log el
                      WHERE el.email = d.email
                        AND el.status = 'sent'
                        AND el.sent_at > NOW() - INTERVAL '14 days'
                  )
                  -- Rule 3: Developer 7-day failure backoff
                  AND NOT EXISTS (
                      SELECT 1
                      FROM email_log el
                      WHERE el.email = d.email
                        AND el.status = 'failed'
                        AND el.sent_at > NOW() - INTERVAL '7 days'
                  )
            """
            params = []
            if country:
                query += " AND a.country = %s"
                params.append(country)

            # Only stores explicitly enabled for outreach. App Store stays off until its
            # reports have been reviewed: set OUTREACH_STORES=google_play,app_store to enable.
            stores = enabled_outreach_stores()
            if only_stores is not None:  # e.g. drop stores whose own quota is used up
                stores = [s for s in stores if s in only_stores]
            query += " AND a.store = ANY(%s)"
            params.append(stores)

            query += " ORDER BY sr.priority DESC, sr.id ASC LIMIT %s"
            params.append(limit)

            cur.execute(query, tuple(params))
            return cur.fetchall()


# ──────────────────────────────────────────────
# Log email sending status
# ──────────────────────────────────────────────
def log_email_result(developer_id: int, email: str, scan_report_id: int, status: str, error: str = None):
    """
    Records sending status in email_log table to prevent duplicate emails.
    Maintains ON CONFLICT (email, scan_report_id) DO UPDATE.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO email_log (developer_id, email, scan_report_id, status, error, sent_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (email, scan_report_id) DO UPDATE SET
                    status  = EXCLUDED.status,
                    error   = EXCLUDED.error,
                    sent_at = NOW()
            """, (developer_id, email, scan_report_id, status, error))
            conn.commit()


# ──────────────────────────────────────────────
# Per-store sender / BCC
# ──────────────────────────────────────────────
def sender_for_store(store: str | None) -> dict:
    """
    Per-store sender identity. Each value falls back to the global setting, then to the
    built-in default, so leaving the *_APP_STORE / *_GOOGLE_PLAY variables unset keeps
    today's behaviour. Example: OUTREACH_FROM_EMAIL_APP_STORE sends iOS mail from its own
    subdomain; OUTREACH_PROVIDER_APP_STORE=smtp2go sends it through SMTP2GO.
    """
    suffix = (store or "").strip().upper()
    def pick(name: str, default):
        return (os.environ.get(f"{name}_{suffix}") if suffix else None) or os.environ.get(name) or default
    provider = pick("OUTREACH_PROVIDER", "resend").strip().lower()
    return {
        "provider": provider,
        "from_email": pick("OUTREACH_FROM_EMAIL", DEFAULT_FROM_EMAIL),
        "reply_to": pick("OUTREACH_REPLY_TO", DEFAULT_REPLY_TO),
        "api_key": pick("SMTP2GO_API_KEY" if provider == "smtp2go" else "RESEND_API_KEY", None),
    }


def bcc_for_store(store: str | None) -> str | None:
    """
    Per-store BCC (e.g. OUTREACH_BCC_EMAIL_APP_STORE): when set, EVERY mail of that store is
    copied to it. Unset -> None (no per-store copy).
    """
    suffix = (store or "").strip().upper()
    v = os.environ.get(f"OUTREACH_BCC_EMAIL_{suffix}") if suffix else None
    return v.strip() if v and v.strip() else None


# ──────────────────────────────────────────────
# Send outreach email via Resend / SMTP2GO
# ──────────────────────────────────────────────
def send_outreach_email(
    to_email: str,
    developer_name: str,
    app_name: str,
    attachments: list[dict] | None = None,
    attachment_paths: list[str] | None = None,
    bcc: list[str] | str | None = None,
    dry_run: bool = True,
    api_key: str | None = None,
    from_email: str | None = None,
    reply_to: str | None = None,
    provider: str = "resend",
) -> dict:
    """
    Constructs the official outreach payload with responsive HTML & PDF excerpt
    and dispatches via Resend (default) or SMTP2GO.
    """
    payload = build_outreach_email(
        to_email=to_email,
        developer_name=developer_name,
        app_name=app_name,
        attachments=attachments,
        attachment_paths=attachment_paths,
        bcc=bcc,
        from_email=from_email or DEFAULT_FROM_EMAIL,
        reply_to=reply_to or DEFAULT_REPLY_TO,
    )
    dispatcher = dispatch_smtp2go_email if provider == "smtp2go" else dispatch_outreach_email
    return dispatcher(
        email_payload=payload,
        dry_run=dry_run,
        api_key=api_key,
    )


def send_report_email(*args, **kwargs):
    """
    Backward-compatibility alias. Redirects legacy calls to send_outreach_email.
    """
    to_email = kwargs.get("to_email") or (args[0] if len(args) > 0 else "")
    developer_name = kwargs.get("developer_name") or (args[1] if len(args) > 1 else "")
    app_name = kwargs.get("app_name") or (args[2] if len(args) > 2 else "")
    dry_run = kwargs.get("dry_run", False)
    return send_outreach_email(
        to_email=to_email,
        developer_name=developer_name,
        app_name=app_name,
        dry_run=dry_run,
    )


# ──────────────────────────────────────────────
# Main Runner
# ──────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Hardened Resend Cold Outreach Runner for App Developers (20 emails/week, 4/day)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate email sending without contacting Resend API"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1,
        help="Target number of successful emails to dispatch in this batch (default: 1, ideal for dispersed cron)"
    )
    parser.add_argument(
        "--daily-quota",
        type=int,
        default=int(os.environ.get("OUTREACH_DAILY_QUOTA", 4)),
        help="Maximum total daily sent limit across all runs (default: 4)"
    )
    parser.add_argument(
        "--weekly-quota",
        type=int,
        default=int(os.environ.get("OUTREACH_WEEKLY_QUOTA", 20)),
        help="Maximum total weekly sent limit (Monday-Sunday) (default: 20)"
    )
    parser.add_argument(
        "--country",
        type=str,
        default=None,
        help="Filter by country code (e.g. tw)"
    )
    parser.add_argument(
        "--test-email",
        type=str,
        default=None,
        help="Override recipient email for manual verification / single live test"
    )
    parser.add_argument(
        "--skip-delay",
        action="store_true",
        help="Skip 180-420s throttle delay (strictly for dry-run or testing)"
    )
    parser.add_argument(
        "--bypass-hours",
        action="store_true",
        help="Bypass working hour and weekend check (strictly for offline testing / emergency manual runs)"
    )
    args = parser.parse_args()

    # Safety Kill-Switch: Protect developers during testing phase
    outreach_enabled = os.environ.get("OUTREACH_ENABLED", "false").lower() in ("true", "1", "yes")
    if not args.dry_run and not outreach_enabled and not args.test_email:
        print("[SAFETY LOCK] OUTREACH_ENABLED is 'false' (testing mode active).")
        print("              Real emails to third-party developers are blocked.")
        print("              Automatically falling back to --dry-run mode for safety.")
        print("              (To test receiving a real email, use: --test-email your_email@example.com)")
        args.dry_run = True

    api_key = os.environ.get("RESEND_API_KEY")
    if not args.dry_run and not api_key:
        print("[!] Error: RESEND_API_KEY environment variable is required for live dispatch.")
        print("    Set RESEND_API_KEY in .env or run with --dry-run for simulation.")
        sys.exit(1)

    # 1. Guard check before starting batch (Timezone: Asia/Taipei)
    # Stores with their own OUTREACH_DAILY_QUOTA_<STORE> are counted separately; all other
    # stores share --daily-quota / --weekly-quota exactly as before.
    now = datetime.now(TAIPEI_TZ)
    enabled_stores = enabled_outreach_stores()
    own_quota = {s: store_quota(s) for s in enabled_stores if store_quota(s)[0] is not None}
    store_counts = {s: list(c) for s, c in get_sent_counts_by_store().items()}
    daily_count = get_daily_sent_count() - sum(store_counts.get(s, [0, 0])[0] for s in own_quota)
    weekly_count = get_weekly_sent_count() - sum(store_counts.get(s, [0, 0])[1] for s in own_quota)

    def quota_check(store, when):
        """(allowed, reason) for one store: working hours + its own or the shared quota."""
        if store in own_quota:
            d_lim, w_lim = own_quota[store]
            d, w = store_counts.get(store, [0, 0])
            return can_dispatch_email(now=when, daily_sent_count=d, weekly_sent_count=w, quota_limit=d_lim,
                                      weekly_quota_limit=w_lim if w_lim is not None else 10**9,
                                      bypass_hours=args.bypass_hours)
        return can_dispatch_email(now=when, daily_sent_count=daily_count, weekly_sent_count=weekly_count,
                                  quota_limit=args.daily_quota, weekly_quota_limit=args.weekly_quota,
                                  bypass_hours=args.bypass_hours)

    print(f"[i] Pre-dispatch Guard check: Sent today={daily_count}/{args.daily_quota}, week={weekly_count}/{args.weekly_quota}, Time={now.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    for s, (d_lim, w_lim) in own_quota.items():
        d, w = store_counts.get(s, [0, 0])
        print(f"    [{s}] own quota: today={d}/{d_lim}, week={w}/{w_lim if w_lim is not None else '-'}")
    open_stores, reasons = [], []
    for s in enabled_stores:
        ok, why = quota_check(s, now)
        (open_stores.append(s) if ok else reasons.append(f"{s}: {why}"))
    if not open_stores:
        print(f"[!] Dispatch halted by Guard policy: {'; '.join(reasons)}")
        return
    if reasons:
        print(f"[i] Skipping store(s) this run: {'; '.join(reasons)}")

    # 2. Query candidate records with 3x buffer to absorb skipped missing PDFs
    candidate_limit = args.limit * 3
    rows = get_pending_report_emails(limit=candidate_limit, country=args.country, only_stores=open_stores)
    if not rows:
        print("[i] No pending scan reports found to email.")
        return

    print(
        f"[i] Retrieved {len(rows)} candidate report(s) "
        f"(target_limit={args.limit}, dry_run={args.dry_run}, country={args.country}, test_email={args.test_email})"
    )

    dispatched_count = 0
    seen_emails: set[str] = set()
    project_root = os.path.dirname(os.path.abspath(__file__))
    for _st in sorted({r[6] for r in rows if r[6]}):
        _b = bcc_for_store(_st)
        if _b:
            print(f"[i] BCC for {_st}: every mail copied to {_b}")

    for idx, row in enumerate(rows, start=1):
        if dispatched_count >= args.limit:
            print(f"\n[✓] Target batch limit of {args.limit} email(s) successfully reached. Concluding run.")
            break

        dev_id, dev_name, db_email, app_db_id, app_id, app_name, store, scan_report_id, version, excerpt_path = row
        recipient = args.test_email if args.test_email else db_email

        # Guard re-check for each recipient (per store)
        current_time = datetime.now(TAIPEI_TZ)
        allowed, reason = quota_check(store, current_time)
        if not allowed:
            print(f"\n[SKIP-QUOTA] {store}: {reason}. Skipping App: {app_name}")
            continue

        # Per-store sender: a store routed to a provider without a key is skipped, NOT logged as
        # failed (a 'failed' row would put the developer on the 7-day backoff for our own mistake).
        sender = sender_for_store(store)
        if not args.dry_run and not (sender["api_key"] or (sender["provider"] == "resend" and api_key)):
            print(f"\n[SKIP-NO-KEY] {store} uses {sender['provider']} but its API key is not set. Skipping App: {app_name}")
            continue

        # Intra-batch developer deduplication: never email the same developer twice in one run
        if not args.test_email and db_email in seen_emails:
            print(f"\n[SKIP-DUPLICATE-DEV] Developer '{db_email}' already emailed in this run. Skipping App: {app_name}")
            continue

        # Physical PDF existence check: strictly refuse to send if PDF excerpt is missing
        if not excerpt_path:
            print(f"\n[SKIP-NO-PDF] Missing excerpt_path in DB for App: {app_name} (report #{scan_report_id}). Skipping.")
            continue

        abs_path = excerpt_path if os.path.isabs(excerpt_path) else os.path.join(project_root, excerpt_path)
        if not os.path.exists(abs_path):
            print(f"\n[SKIP-FILE-MISSING] Excerpt PDF file not found at '{abs_path}' for App: {app_name}. Skipping.")
            continue

        # English Language Guard: strictly prevent sending legacy Chinese PDF reports
        try:
            from PyPDF2 import PdfReader
            _reader = PdfReader(abs_path)
            _first_page_text = _reader.pages[0].extract_text() or ""
            if "檢測報告" in _first_page_text:
                print(f"\n[SKIP-LEGACY-ZH] Excerpt PDF for '{app_name}' is in legacy Chinese format. Skipping until regenerated to English.")
                continue
        except Exception as _e:
            print(f"    [WARN] Unable to inspect language for '{abs_path}': {_e}")

        attachment_paths = [abs_path]

        # Per-store BCC (OUTREACH_BCC_EMAIL_<STORE>): every mail of that store is copied,
        # except when the recipient is the BCC address itself (e.g. --test-email to it).
        store_bcc = bcc_for_store(store)
        effective_bcc = [store_bcc] if (store_bcc and recipient
                                        and store_bcc.lower() != recipient.strip().lower()) else None

        print(f"\n--- [{dispatched_count + 1}/{args.limit}] Processing App: {app_name} (ID: {app_id}) ---")
        print(f"    Recipient: {recipient} (Dev: {dev_name})")
        if effective_bcc:
            print(f"    [BCC NOTIFICATION] Copy directed to: {effective_bcc}")
        print(f"    [ATTACHMENT] Verified 2-page PDF excerpt: {abs_path}")
        if args.test_email:
            print(f"    [TEST MODE] Original Dev Email: {db_email} overridden to {args.test_email}")

        try:
            if sender["from_email"] != DEFAULT_FROM_EMAIL or sender["provider"] != "resend":
                print(f"    [SENDER] {store}: {sender['from_email']} via {sender['provider']}")
            res = send_outreach_email(
                to_email=recipient,
                developer_name=dev_name,
                app_name=app_name,
                attachment_paths=attachment_paths,
                bcc=effective_bcc,
                dry_run=args.dry_run,
                api_key=sender["api_key"] or (api_key if sender["provider"] == "resend" else None),
                from_email=sender["from_email"],
                reply_to=sender["reply_to"],
                provider=sender["provider"],
            )

            if res.get("ok"):
                mode_str = "[DRY-RUN]" if args.dry_run else "[LIVE]"
                msg_id = res.get("id", "N/A")
                print(f"{mode_str} [+] Successfully processed outreach to {recipient} (Msg ID: {msg_id})")

                # If test mode, log as 'test' so it doesn't block actual developer or pollute production stats
                if args.test_email:
                    log_status = "test"
                else:
                    log_status = "dry_run" if args.dry_run else "sent"

                log_email_result(
                    developer_id=dev_id,
                    email=recipient if args.test_email else db_email,
                    scan_report_id=scan_report_id,
                    status=log_status,
                )

                if not args.test_email:
                    seen_emails.add(db_email)

                if not args.dry_run and not args.test_email:
                    if store in own_quota:
                        c = store_counts.setdefault(store, [0, 0])
                        c[0] += 1
                        c[1] += 1
                    else:
                        daily_count += 1
                        weekly_count += 1

                dispatched_count += 1
            elif res.get("account_error"):
                # Provider refused our key/account (401/403). Every further send through it would
                # fail the same way, and it is not the developer's fault: stop this store for the
                # run and do NOT write a 'failed' row (that would start their 7-day backoff).
                print(f"[!] {sender['provider']} refused the account/key for {store}: {res.get('error')}")
                print(f"    Stopping {store} for this run; nothing logged against the developer.")
                open_stores = [s for s in open_stores if s != store]
                own_quota[store] = (0, 0)  # quota_check() now skips this store
                if not open_stores:
                    break
                continue
            else:
                err_msg = res.get("error", "Unknown dispatch failure")
                print(f"[!] Dispatch failed for {recipient}: {err_msg}")
                log_email_result(
                    developer_id=dev_id,
                    email=recipient if args.test_email else db_email,
                    scan_report_id=scan_report_id,
                    status="failed",
                    error=err_msg,
                )

        except Exception as e:
            print(f"[!] Exception during dispatch for {recipient}: {e}")
            log_email_result(
                developer_id=dev_id,
                email=recipient if args.test_email else db_email,
                scan_report_id=scan_report_id,
                status="failed",
                error=str(e),
            )

        # 3. Throttle delay between emails (only if more to send)
        if dispatched_count < args.limit and idx < len(rows):
            if args.skip_delay:
                print("[i] Skip delay flag active; proceeding immediately to next email.")
            else:
                delay = get_random_throttle_delay(180, 420)
                print(f"[i] Simulating human throttle delay: sleeping for {delay} seconds ({delay // 60}m {delay % 60}s)...")
                time.sleep(delay)

    print(f"\n[✓] Batch finished. Total dispatched in this run: {dispatched_count}/{args.limit}")


if __name__ == "__main__":
    main()
