from __future__ import annotations

import os
import sys
import time
import threading

# 確保專案根目錄在 sys.path 中
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from db.scan_tasks import fetch_scan_task, mark_scan_done, mark_scan_failed, reset_stuck_scan_tasks


# ──────────────────────────────────────────────────────────────
# 檢測系統（等拿到檔案再實作）
# ──────────────────────────────────────────────────────────────
import json
import re
import requests

# 載入 .env
from config import load_env
load_env()

DETECTION_API = os.environ.get("DETECTION_API", "http://172.27.0.19:5001/analyze_apk")
PDF_API = os.environ.get("PDF_API", "http://172.27.0.14:8080/api/report")
FRIDA_RESULT_JSON = os.environ.get("FRIDA_RESULT_JSON", "")
# App Store tasks go to islab53 ios_static over Tailscale: POST /analyze_ipa, then poll /status/<job_id>
IOS_DETECTION_API = os.environ.get("IOS_DETECTION_API", "http://100.117.29.74:8000/analyze_ipa")
IOS_POLL_INTERVAL = int(os.environ.get("IOS_POLL_INTERVAL", 10))

# PDF 產生器把每個字串放進表格的一格；一格比一頁高時 reportlab 會丟 LayoutError（HTTP 500）。
# ios_static 從二進位抽網址時，偶爾會把幾千個字元的網址黏成一串（2026-12-04 Microsoft Loop）。
MAX_REPORT_STRING = int(os.environ.get("MAX_REPORT_STRING", 2000))
MAX_URL_LENGTH = 300
MAX_URL_COUNT = 500
_URL_START = re.compile(r"(?=https?://)")


def _split_urls(value) -> list:
    """Splits glued 'http://a...http://b...' runs into separate URLs, trimmed and de-duplicated."""
    out, seen = [], set()
    for item in value if isinstance(value, list) else [value]:
        if not isinstance(item, str):
            continue
        for part in _URL_START.split(item):
            part = part.strip()
            if not part:
                continue
            if len(part) > MAX_URL_LENGTH:
                part = part[:MAX_URL_LENGTH] + "…"
            if part not in seen:
                seen.add(part)
                out.append(part)
    if len(out) > MAX_URL_COUNT:
        out = out[:MAX_URL_COUNT] + [f"… ({len(out) - MAX_URL_COUNT} more)"]
    return out


def limit_report_strings(obj, key: str | None = None):
    """
    Keeps the report JSON printable: url_list entries are split and capped, and any other
    string longer than MAX_REPORT_STRING is cut (such a run is extraction noise, not a finding).
    """
    if isinstance(obj, dict):
        return {k: (_split_urls(v) if k == "url_list" else limit_report_strings(v, k)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [limit_report_strings(v, key) for v in obj]
    if isinstance(obj, str) and len(obj) > MAX_REPORT_STRING:
        return obj[:MAX_REPORT_STRING] + f" … [truncated {len(obj) - MAX_REPORT_STRING} chars]"
    return obj


def _ios_error_summary(error) -> str:
    """Last meaningful line of the ios_static traceback (e.g. "KeyError: 'Flags'"), not a cut-off tail."""
    lines = [ln.strip() for ln in str(error or "").splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "unknown error"


def _run_ios_detection(file_bytes: bytes, filename: str, file_hash: str, timeout: int) -> dict:
    """
    islab53 ios_static: POST /analyze_ipa (multipart file+hash) -> 202 {job_id},
    then poll GET /status/<job_id> until {"status": "success", "result": {...}}.
    Without an S3 key the job returns the report JSON instead of uploading a PDF.
    """
    res = requests.post(IOS_DETECTION_API,
                        files={"file": (filename, file_bytes, "application/octet-stream")},
                        data={"hash": file_hash}, timeout=600)
    res.raise_for_status()
    job_id = res.json()["job_id"]
    status_url = IOS_DETECTION_API.rsplit("/", 1)[0] + f"/status/{job_id}"
    print(f"[DETECTION] iOS job {job_id} queued on {IOS_DETECTION_API}")

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        time.sleep(IOS_POLL_INTERVAL)
        try:
            body = requests.get(status_url, timeout=30).json()
        except Exception as e:
            print(f"[DETECTION] status poll error (will retry): {e}")
            continue
        state = body.get("status")
        if state == "success":
            return body["result"]
        if state == "failed":
            err = str(body.get("error") or "")
            print(f"[DETECTION] iOS job {job_id} failed; ios_static traceback tail:\n{err[-1500:]}")
            raise Exception(f"iOS detection failed: {_ios_error_summary(err)}")
        now = (state, body.get("step"), body.get("message"))
        if now != last:
            print(f"[DETECTION] iOS job {job_id}: {state} step={body.get('step')}/{body.get('total')} {body.get('message') or ''}")
            last = now
    raise Exception(f"iOS detection timed out after {timeout}s (job {job_id})")


def run_detection(apk_path: str, app_name: str | None = None, store: str | None = None,
                  meta: dict | None = None) -> str | None:
    """
    呼叫檢測系統分析 APK / IPA，並呼叫 PDF 產生器產出報告。
    store='app_store'：送 islab53 ios_static（IOS_DETECTION_API），輪詢 /status 取回 JSON。
    其他（Android）相容支援：
      1. 方案 B: android-static-wrapper (http://172.27.0.19:5001/analyze_apk) 直接同步回傳 JSON 報告
      2. 方案 A: 舊版 webapp (http://localhost:8080/upload) 讀取本地 test_zh.json
    meta（選填）：iOS 會寫入 meta["analysis_mode"]（lite / full），供 mark_scan_done 存進資料庫。
    """
    if not apk_path or not os.path.exists(apk_path):
        print(f"[WARN] APK file not found: {apk_path}")
        return None

    reports_dir = os.environ.get("REPORTS_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports"))
    os.makedirs(reports_dir, exist_ok=True)
    basename = os.path.splitext(os.path.basename(apk_path))[0]
    output_pdf_path = os.path.join(reports_dir, f"{basename}_report.pdf")

    target_api = IOS_DETECTION_API if store == "app_store" else DETECTION_API
    print(f"[DETECTION] 1/3 Uploading {apk_path} (store={store or 'google_play'}) to {target_api}...")
    report_data = None
    pkg_name = ""
    stage = "detection"
    try:
        import hashlib
        with open(apk_path, "rb") as f:
            apk_bytes = f.read()

        file_hash = hashlib.sha256(apk_bytes).hexdigest()
        filename = os.path.basename(apk_path)

        if store == "app_store":
            detection_timeout = int(os.environ.get("DETECTION_TIMEOUT", 3600))
            report_data = _run_ios_detection(apk_bytes, filename, file_hash, detection_timeout)
            mode = (report_data.get("analysis") or {}).get("mode", "unknown")
            if meta is not None:
                meta["analysis_mode"] = mode
            print(f"[DETECTION] 2/3 iOS analysis completed ({mode} mode). JSON report received!")
        # 根據 DETECTION_API 判斷呼叫協議
        elif "analyze_apk" in DETECTION_API:
            # 方案 B: android-static-wrapper
            files = {"file": (filename, apk_bytes, "application/octet-stream")}
            data = {"hash": file_hash}
            res = requests.post(DETECTION_API, files=files, data=data, timeout=600)
            res.raise_for_status()
            report_data = res.json()
            print(f"[DETECTION] 2/3 Analysis completed by wrapper. JSON report received!")
        else:
            # 方案 A: 舊版 webapp (/upload)
            files = {"upload_file": (filename, apk_bytes, "application/octet-stream")}
            res = requests.post(DETECTION_API, files=files, timeout=600)
            res.raise_for_status()
            pkg_name = res.cookies.get("apk_name", "")
            print(f"[DETECTION] 2/3 Upload accepted by base engine. Package: {pkg_name}")

        # 若檢測 API 未直接回傳 JSON，則嘗試從硬碟路徑尋找 (相容舊版)
        if not report_data:
            candidates = [
                FRIDA_RESULT_JSON,
                os.path.expanduser("~/Documents/android_detection_system/Frida/test_zh.json"),
                os.path.expanduser("~/Documents/android_detection_system/Frida/test.json"),
                os.path.expanduser("~/Documents/Docker_test/androiddynamicsystem/Frida/test_zh.json"),
                os.path.expanduser("~/Documents/Docker_test/androiddynamicsystem/Frida/test.json"),
            ]
            if pkg_name:
                candidates.insert(0, os.path.expanduser(f"~/Documents/android_detection_system/Frida/static_analysis_result/{pkg_name}.json"))
                candidates.insert(1, os.path.expanduser(f"~/Documents/Docker_test/androiddynamicsystem/Frida/static_analysis_result/{pkg_name}.json"))

            report_json_path = None
            for c in candidates:
                if c and os.path.exists(c):
                    report_json_path = c
                    break

            if not report_json_path:
                print(f"[ERROR] Expected report JSON not found in candidates: {candidates}")
                return None

            print(f"[DETECTION] Reading report JSON from {report_json_path}")
            with open(report_json_path, "r", encoding="utf-8") as jf:
                report_data = json.load(jf)

        # 4. 資料清洗與英文國際化：
        #    a. 使用爬蟲乾淨資料覆蓋底層反編譯亂碼 (~)^ 等)
        #    b. 強制設定 lang = 'en'，確保產出全英文 PDF 報告
        clean_basename = os.path.basename(apk_path)
        clean_name = app_name or os.path.splitext(clean_basename)[0]

        if report_data and isinstance(report_data, dict):
            # 強制指定英文語系，不生成中文報告
            report_data["lang"] = "en"

            for section in ("system", "result"):
                if section in report_data and isinstance(report_data[section], dict):
                    target_dict = report_data[section]
                    target_dict["file_name"] = clean_basename
                    target_dict["app_name"] = clean_name
                    # 移除多餘的駝峰命名鍵，避免在 PDF 上印出未翻譯的 label.filename 和 label.appname
                    target_dict.pop("fileName", None)
                    target_dict.pop("appName", None)

            # 過長字串（黏在一起的網址等）會讓 PDF 產生器 500，先切開／截短
            report_data = limit_report_strings(report_data)

        # 呼叫 PDF 產生器 (15148 或 172.27.0.14:8080)
        stage = "pdf"
        print(f"[DETECTION] 3/3 Requesting PDF generation from ({PDF_API})...")
        pdf_res = requests.post(PDF_API, json=report_data, timeout=60)
        pdf_res.raise_for_status()

        # 寫入最終 PDF 檔案
        with open(output_pdf_path, "wb") as pf:
            pf.write(pdf_res.content)

        print(f"[DETECTION] Success! PDF generated at: {output_pdf_path}")
        return output_pdf_path

    except Exception as e:
        print(f"[ERROR] Detection or PDF generation failed: {e}")
        if meta is not None:
            # scan_worker puts this in scan_reports.last_error; the prefix tells PDF failures apart
            meta["error"] = (f"PDF generation: {e}" if stage == "pdf" else str(e))[:500]
        return None


# ──────────────────────────────────────────────────────────────
# 擷取 PDF 前兩頁
# ──────────────────────────────────────────────────────────────
def extract_first_pages(pdf_path: str, n: int = 2) -> str | None:
    """擷取 PDF 前 n 頁，失敗時回傳 None"""
    if not pdf_path or not os.path.exists(pdf_path):
        print(f"[WARN] Cannot extract excerpt, source PDF does not exist: {pdf_path}")
        return None

    excerpt_path = pdf_path.replace(".pdf", "_excerpt.pdf") if pdf_path.endswith(".pdf") else f"{pdf_path}_excerpt.pdf"

    try:
        try:
            import PyPDF2
            PdfReader = PyPDF2.PdfReader
            PdfWriter = PyPDF2.PdfWriter
        except ImportError:
            import pypdf
            PdfReader = pypdf.PdfReader
            PdfWriter = pypdf.PdfWriter

        reader = PdfReader(pdf_path)
        writer = PdfWriter()

        total_pages = len(reader.pages)
        pages_to_extract = min(n, total_pages)

        for i in range(pages_to_extract):
            writer.add_page(reader.pages[i])

        os.makedirs(os.path.dirname(os.path.abspath(excerpt_path)), exist_ok=True)
        with open(excerpt_path, "wb") as f_out:
            writer.write(f_out)

        return excerpt_path if os.path.exists(excerpt_path) else None
    except Exception as e:
        print(f"[WARN] Failed to extract PDF excerpt from {pdf_path}: {e}")
        return None


# ──────────────────────────────────────────────────────────────
# 單個 Scanner Worker
# ──────────────────────────────────────────────────────────────
def scan_worker(worker_id: int, batch_limit: int = 0, store_filter: str | None = None):
    """單個檢測執行緒，支援批次上限與結束"""
    print(f"[SCANNER-{worker_id}] started (batch_limit={batch_limit})")
    scan_once = os.environ.get("SCAN_ONCE", "false").lower() in ("true", "1", "yes")
    processed_count = 0

    while True:
        task = fetch_scan_task(store_filter)
        
        if not task:
            if scan_once or batch_limit > 0:
                print(f"[SCANNER-{worker_id}] No pending scan tasks found. Exiting.")
                return
            time.sleep(1)
            continue
        
        # 從 scan_reports 領到的任務
        task_id, app_db_id, version, apk_path = task
        
        try:
            print(f"[SCANNER-{worker_id}] Scanning app_db_id={app_db_id}, version={version}")
            
            # 查詢真實 app_name 以優化報告封面
            app_name = None
            store = None
            try:
                from db.connection import get_connection
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT a.app_name, a.store, sr.report_app_name
                            FROM scan_reports sr JOIN apps a ON a.id = sr.app_db_id
                            WHERE sr.id = %s
                        """, (task_id,))
                        r = cur.fetchone()
                        if r:
                            app_name, store = (r[2] or r[0]), r[1]
                            # Freeze the cover name so mail.py uses the same one later: the App Store
                            # crawler rewrites apps.app_name with whichever storefront it saw last.
                            if not r[2] and r[0]:
                                cur.execute("UPDATE scan_reports SET report_app_name = %s "
                                            "WHERE id = %s AND report_app_name IS NULL", (r[0], task_id))
                                conn.commit()
            except Exception:
                pass

            # 1. 檢測 APK / IPA (帶入真實名稱與自動清洗)
            meta: dict = {}
            report_path = run_detection(apk_path, app_name=app_name, store=store, meta=meta)
            if not report_path or not os.path.exists(report_path):
                raise Exception(f"Detection failed: {meta.get('error') or 'no valid report PDF generated'}")
            
            # 2. 擷取前兩頁
            excerpt_path = extract_first_pages(report_path)
            if not excerpt_path or not os.path.exists(excerpt_path):
                raise Exception("Excerpt extraction failed: no excerpt PDF generated")
            
            # 3. 標記完成
            mark_scan_done(task_id, report_path, excerpt_path, analysis_mode=meta.get("analysis_mode"))
            processed_count += 1
            print(f"[SCANNER-{worker_id}] Done: app_db_id={app_db_id} ({processed_count}/{batch_limit if batch_limit else '∞'})")

            # 4. 自動清理龐大的原始 APK 檔案，節省硬碟空間 (保留 PDF 完整報告與前兩頁節錄)
            if os.environ.get("CLEANUP_APK", "true").lower() in ("true", "1", "yes"):
                try:
                    if apk_path and os.path.exists(apk_path):
                        os.remove(apk_path)
                        print(f"[SCANNER-{worker_id}] Cleaned up raw APK: {apk_path}")
                except Exception as ex:
                    print(f"[WARN] Failed to remove raw APK {apk_path}: {ex}")

            if scan_once:
                print(f"[SCANNER-{worker_id}] Single task completed. Exiting (SCAN_ONCE=true).")
                return

            if batch_limit > 0 and processed_count >= batch_limit:
                print(f"[SCANNER-{worker_id}] Reached batch limit ({batch_limit}). Exiting.")
                return
            
        except Exception as e:
            print(f"[SCANNER-{worker_id}] Failed: {e}")
            mark_scan_failed(task_id, str(e))


# ──────────────────────────────────────────────────────────────
# 啟動 Worker
# ──────────────────────────────────────────────────────────────
def worker(batch_limit: int = 0, store_filter: str | None = None):
    """啟動 Scanner 服務"""
    scan_once = os.environ.get("SCAN_ONCE", "false").lower() in ("true", "1", "yes")
    if scan_once:
        batch_limit = 1
    worker_count = 1 if (scan_once or batch_limit > 0) else int(os.environ.get("SCAN_WORKERS", 2))

    print(f"[SCANNER] Starting {worker_count} workers (SCAN_ONCE={scan_once}, batch_limit={batch_limit}, store={store_filter or 'any'})")
    if not store_filter:
        print("[SCANNER][WARN] No --store given: this run takes both Android and iOS tasks. "
              "Scheduled runs should pass --store google_play / --store app_store.")

    # 回收卡住的任務：worker 被中斷時任務會一直停在 running。門檻必須大於 iOS 的
    # DETECTION_TIMEOUT（預設 3600 秒），才不會把另一條線正在跑的任務搶回來。
    stuck_min = int(os.environ.get("STUCK_TIMEOUT_MIN", 90))
    try:
        recovered = reset_stuck_scan_tasks(stuck_min)
        if recovered:
            print(f"[SCANNER] Recovered {len(recovered)} task(s) stuck in 'running' > {stuck_min} min: {recovered}")
    except Exception as e:
        print(f"[SCANNER][WARN] reset_stuck_scan_tasks failed: {e}")

    threads = [
        threading.Thread(target=scan_worker, args=(i, batch_limit, store_filter), daemon=False)
        for i in range(worker_count)
    ]
    
    for t in threads:
        t.start()
    
    for t in threads:
        t.join()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Scanner Worker for APK Static Analysis & English PDF Reports")
    parser.add_argument("--once", action="store_true", help="Scan only one task and exit")
    parser.add_argument("--store", choices=["google_play", "app_store"], default=None,
                        help="Only take tasks of this store (default: any)")
    parser.add_argument("--batch", type=int, default=int(os.environ.get("SCAN_BATCH", 0)), help="Scan up to N tasks and exit cleanly")
    args = parser.parse_args()

    if args.once:
        os.environ["SCAN_ONCE"] = "true"

    worker(batch_limit=args.batch, store_filter=args.store)