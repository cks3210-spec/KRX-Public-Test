#!/usr/bin/env bash
# Operates only in an ephemeral Actions checkout. Never force-push.
set -euo pipefail
base=$1
result=$2
day=$3
mode=${4:-full}
ref=${5:-$day}
[[ "$day" =~ ^20[0-9]{6}$ ]] || exit 2
[[ "$mode" == full || "$mode" == shares || "$mode" == legacy-stage5 || "$mode" == kis || "$mode" == stage10 || "$mode" == legacy-r4 || "$mode" == legacy-r5 || "$mode" == filing || "$mode" == kis-session || "$mode" == kis-reserve || "$mode" == kis-compare || "$mode" == r14-price-join ]] || exit 2
[[ "$(git rev-parse "$result^")" == "$base" ]] || { echo 'PUBLISH_BASE_MISMATCH'; exit 2; }
# Protect input identities, code, and shared output directories. Changes to
# unrelated reports can be merged; anything affecting evaluation must be rerun.
protected=(scripts .github/workflows data/summary.json data/latest.csv data/v5_financial_m/filing_refresh data/v5_official_market_archive data/v5_official_shareclass_archive)
case "$mode" in
  kis-session|kis-reserve|kis-compare)
    [[ "$ref" =~ ^20[0-9]{6}$ ]] || exit 2
    protected=(scripts/v5_full_safe_publish.sh .github/workflows/v5-kis-valuation-pilot.yml "data/v5_official_market_archive/$ref.csv")
    if [[ "$mode" == kis-compare ]]; then
      protected+=(data/latest.csv data/summary.json "data/v5_kis_valuation/sessions/$ref" data/v5_financial_m/filing_refresh/candidate_regrade/latest_status.json)
    else
      protected+=(data/v5_kis_valuation/token_attempt.json "data/v5_kis_valuation/sessions/$day")
      if [[ "$mode" == kis-reserve ]]; then protected+=(data/latest.csv data/summary.json); fi
    fi
    ;;
  r14-price-join) protected=(scripts/v5_full_safe_publish.sh .github/workflows/v5-r14-daily-official-price-join.yml data/summary.json data/latest.csv data/daily_70d.csv.gz "data/v5_official_market_archive/$day.csv" data/v5_integrated/last_market_date.txt data/v5_financial_m/status.json v5_reports/stage28/r14_eligible_research_candidates.json v5_reports/r14_daily_market_join) ;;
  filing) protected+=(data/v5_financial_m/status.json data/v5_financial_m/dart_financial_cache.json data/v5_financial_m/corp_map.json data/v5_financial_m/annual_financial_index_m.csv data/v5_financial_m/dart_disclosure_evidence.json) ;;
  full) protected+=(data/daily_70d.csv.gz "data/v5_kis_valuation/sessions/$day" data/v5_share_evidence data/v5_stage7_reviewed data/v5_full_research) ;;
  shares) protected+=(data/v5_share_evidence) ;;
  legacy-stage5) protected+=(v5_reports/v5_integrated_research data/v5_kis_valuation/sessions) ;;
  kis) protected+=(data/v5_kis_valuation) ;;
  stage10) protected=(scripts/v5_full_safe_publish.sh .github/workflows/v5-stage10-briefing-integration.yml data/summary.json data/v5_full_research/latest_status.json data/v5_stage10) ;;
  legacy-r4) protected+=(data/v5_fullmarket_r4) ;;
  legacy-r5) protected+=(data/v5_fullmarket_r4 data/v5_research_r5) ;;
esac
# Always protect the exact paths written by this commit, regardless of mode.
while IFS= read -r -d '' path; do protected+=("$path"); done < <(git diff --name-only -z "$base" "$result")
for attempt in 1 2 3; do
  git fetch --no-tags origin main
  remote=$(git rev-parse FETCH_HEAD)
  if [[ "$remote" == "$base" ]]; then
    git reset --hard "$result"
  else
    if ! git diff --quiet "$base" "$remote" -- "${protected[@]}"; then
      echo 'HOLD_REMOTE_INPUT_OR_OUTPUT_CHANGED'; git diff --name-only "$base" "$remote" -- "${protected[@]}"; exit 1
    fi
    git reset --hard "$remote"
    git cherry-pick "$result"
  fi
  if git push origin HEAD:main; then echo 'SAFE_PUBLISH_SUCCESS'; exit 0; fi
  if [[ "$attempt" != 3 ]]; then sleep "$attempt"; fi
done
echo 'SAFE_PUBLISH_RETRY_EXHAUSTED'; exit 1
