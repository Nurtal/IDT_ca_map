#!/usr/bin/env bash
# PROTOTYPE — one night of reading by the local model.
#
#   pipeline/prototype/night.sh [N] [UNTIL]      default: 250 articles (about 2.5 min each with --think), stop starting new ones at 07:00
#
# Run it by hand at night (nohup ... &), or from cron:
#   0 22 * * 1-5  /home/drfox/workspace/IDT_ca_map/pipeline/prototype/night.sh 250 07:00
#
# It fetches the texts of the next N pending tier-0 primary articles, then lets the model read
# them one at a time, at low CPU priority. The model is unloaded at the end so the GPU is free
# in the morning. Output: pipeline/state/llm/night_<date>/ (see llm_extract.py). The queue and
# data/raw are not touched: the records wait for review.
set -euo pipefail
cd "$(dirname "$0")/../.."
N=${1:-250}
UNTIL=${2:-07:00}
RUN=night_$(date +%Y%m%d)
mkdir -p pipeline/state/llm/$RUN
LOG=pipeline/state/llm/$RUN/log.txt
{
  echo "== $(date -Is) start: $N articles, until $UNTIL"
  python3 pipeline/cli.py fetch-texts --next "$N" --tier 0 --primary
  nice -n 10 python3 pipeline/prototype/llm_extract.py run --think --next "$N" --tier 0 --until "$UNTIL" --run "$RUN"
  echo "== $(date -Is) end"
} >>"$LOG" 2>&1
