#!/usr/bin/env bash
# iOS pipeline smoke test on islab120: download ONE free IPA -> islab53 analysis -> PDF.
# Never sends email (mail.py is not called, and OUTREACH_STORES keeps app_store disabled).
#   scripts/ios_e2e_test.sh            # pick a random candidate
#   scripts/ios_e2e_test.sh 596642855  # force a specific App Store trackId
set -uo pipefail
cd "$(dirname "$0")/.."
LOG="logs/ios_e2e_$(date +%Y%m%d_%H%M%S).log"
mkdir -p logs

{
  echo "== 1/2 download + queue =="
  if [ $# -gt 0 ]; then
    venv/bin/python seed_ios_scan.py --app-id "$1"
  else
    venv/bin/python seed_ios_scan.py --target-queue 1 --pool-factor 20
  fi
  rc=$?
  if [ $rc -ne 0 ]; then echo "seeder exited with $rc, stopping"; exit $rc; fi

  echo "== 2/2 analyse on islab53 + PDF =="
  venv/bin/python scanner/worker.py --store app_store --batch 1

  echo "== result =="
  docker exec mobile-app-dev-database-db-1 psql -U crawler -d appcrawler -c \
    "SELECT sr.id, a.app_id, a.app_name, sr.version, sr.status, sr.excerpt_path, left(sr.last_error, 120) AS last_error
       FROM scan_reports sr JOIN apps a ON a.id = sr.app_db_id
      WHERE a.store = 'app_store' AND sr.status <> 'skipped'
      ORDER BY sr.updated_at DESC LIMIT 3"
} 2>&1 | tee "$LOG"
echo "log: $LOG"
