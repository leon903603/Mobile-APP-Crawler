from __future__ import annotations

from db.connection import get_connection


# ──────────────────────────────────────────────────────────────────────────────
# CHECK IF SCAN ALREADY COMPLETED (Deduplication)
# ──────────────────────────────────────────────────────────────────────────────

def is_scan_completed(app_db_id: int, version: str) -> bool:
    """
    Checks if a scan report for this app and version is already completed ('done').
    Allows crawlers to completely skip expensive APK download and analysis.
    """
    if not app_db_id:
        return False
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT 1 FROM scan_reports
                WHERE app_db_id = %s AND version = %s AND status = 'done'
                LIMIT 1
            """, (app_db_id, version))
            return cur.fetchone() is not None


# ──────────────────────────────────────────────────────────────────────────────
# INSERT SCAN TASK
# ──────────────────────────────────────────────────────────────────────────────

def insert_scan_task(app_db_id: int, version: str, apk_path: str, priority: int = 0,
                     report_app_name: str | None = None) -> int | None:
    """
    Inserts a new scan task for an app version with priority weighting.
    report_app_name (optional) freezes the name used on the PDF cover and in the mail subject;
    apps.app_name keeps changing with the storefront the crawler saw last.
    Returns the task id, or existing id if duplicate.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO scan_reports (app_db_id, version, apk_path, status, priority, report_app_name)
                VALUES (%s, %s, %s, 'pending', %s, %s)
                ON CONFLICT (app_db_id, version) DO UPDATE SET
                    apk_path   = EXCLUDED.apk_path,
                    priority   = GREATEST(EXCLUDED.priority, scan_reports.priority),
                    report_app_name = COALESCE(EXCLUDED.report_app_name, scan_reports.report_app_name),
                    status     = CASE
                        WHEN scan_reports.status = 'dead' THEN 'pending'
                        ELSE scan_reports.status
                    END,
                    updated_at = NOW()
                RETURNING id
            """, (app_db_id, version, apk_path, priority, report_app_name))
            row = cur.fetchone()
            conn.commit()
            return row[0] if row else None


# ──────────────────────────────────────────────────────────────────────────────
# FETCH SCAN TASK (safe for concurrent workers with FOR UPDATE SKIP LOCKED)
# ──────────────────────────────────────────────────────────────────────────────

def fetch_scan_task(store: str | None = None) -> tuple | None:
    """
    Atomically claims one pending scan task ordered by priority DESC, id ASC.
    Uses UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED) so multiple
    threads / containers never claim the same row.
    Returns (id, app_db_id, version, apk_path) or None.
    """
    with get_connection() as conn:
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                cur.execute("""
                    UPDATE scan_reports
                    SET    status     = 'running',
                           locked_at  = NOW(),
                           updated_at = NOW()
                    WHERE  id = (
                        SELECT sr.id
                        FROM   scan_reports sr
                        JOIN   apps a ON a.id = sr.app_db_id
                        WHERE  sr.status = 'pending'
                          AND  (%s::text IS NULL OR a.store = %s::text)
                        ORDER  BY sr.priority DESC, sr.id ASC
                        FOR UPDATE OF sr SKIP LOCKED
                        LIMIT  1
                    )
                    RETURNING id, app_db_id, version, apk_path
                """, (store, store))
                task = cur.fetchone()
                conn.commit()
                return task
            except Exception as e:
                conn.rollback()
                print(f"[SCAN QUEUE ERROR] fetch_scan_task: {e}")
                return None


# ──────────────────────────────────────────────────────────────────────────────
# MARK SCAN DONE
# ──────────────────────────────────────────────────────────────────────────────

def mark_scan_done(task_id: int, report_path: str, excerpt_path: str = None,
                   analysis_mode: str | None = None):
    """
    analysis_mode: iOS only ('lite' when the IPA is FairPlay-encrypted, 'full' otherwise),
    taken from the ios_static result's top-level `analysis.mode`. Android leaves it NULL.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE scan_reports
                SET    status        = 'done',
                       report_path   = %s,
                       excerpt_path  = %s,
                       analysis_mode = %s,
                       updated_at    = NOW()
                WHERE  id = %s
            """, (report_path, excerpt_path, analysis_mode, task_id))
            conn.commit()


# ──────────────────────────────────────────────────────────────────────────────
# MARK SCAN FAILED
# ──────────────────────────────────────────────────────────────────────────────

def mark_scan_failed(task_id: int, error: str = None):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE scan_reports
                SET    status     = CASE WHEN retries + 1 >= 3 THEN 'dead' ELSE 'pending' END,
                       retries    = retries + 1,
                       last_error = %s,
                       updated_at = NOW()
                WHERE  id = %s
            """, (error, task_id))
            conn.commit()


# ──────────────────────────────────────────────────────────────────────────────
# RESET STUCK SCAN TASKS
# ──────────────────────────────────────────────────────────────────────────────

def reset_stuck_scan_tasks(timeout_minutes: int = 60) -> list[int]:
    """Puts 'running' tasks locked longer than timeout_minutes back to 'pending'. Returns their ids."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE scan_reports
                SET    status     = 'pending',
                       retries    = retries + 1,
                       updated_at = NOW()
                WHERE  status    = 'running'
                  AND  locked_at < NOW() - (INTERVAL '1 minute' * %s)
                RETURNING id
            """, (timeout_minutes,))
            ids = [r[0] for r in cur.fetchall()]
            conn.commit()
            return ids
