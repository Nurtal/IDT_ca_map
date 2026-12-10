#!/usr/bin/env bash
# PROTOTYPE — the local model reads every pending primary article of tiers 1 and 2, on GPU 0 only.
#
#   nohup setsid pipeline/prototype/all.sh >/dev/null 2>&1 &
#
# Starts its own Ollama on 127.0.0.1:11435 that sees GPU 0 only (CUDA_VISIBLE_DEVICES=0; Vulkan
# off, or it finds GPU 1 again), then, per tier, alternates: fetch the texts of the next CHUNK
# articles, let the model read them. A run resumes: done.jsonl in each run dir is skipped.
# Output: pipeline/state/llm/all_tier<T>/ ; log in pipeline/state/llm/all.log.
# The queue and data/raw are not touched.
set -uo pipefail
cd "$(dirname "$0")/../.."
CHUNK=${CHUNK:-200}
MODEL=${CAMAP_LLM:-qwen3.8}
LOG=pipeline/state/llm/all.log
export OLLAMA_HOST=http://127.0.0.1:11435

CUDA_VISIBLE_DEVICES=0 GGML_VK_VISIBLE_DEVICES="" OLLAMA_VULKAN=false \
  OLLAMA_HOST=127.0.0.1:11435 OLLAMA_MODELS=/usr/share/ollama/.ollama/models \
  OLLAMA_NOPRUNE=1 OLLAMA_KEEP_ALIVE=30m \
  ollama serve >>pipeline/state/llm/ollama_gpu0.log 2>&1 &
SERVER=$!
trap 'kill $SERVER 2>/dev/null' EXIT
until curl -s 127.0.0.1:11435/api/tags >/dev/null; do sleep 1; done

chunk() {  # the next $2 pending primary PMIDs of tier $1 not yet read in its run
  python3 - "$1" "$2" <<'EOF'
import json, sys
from pathlib import Path
sys.path.insert(0, "pipeline")
from camap.corpus import next_pending
t, n = int(sys.argv[1]), int(sys.argv[2])
done_path = Path(f"pipeline/state/llm/all_tier{t}/done.jsonl")
done = {json.loads(l)["pmid"] for l in done_path.open()} if done_path.exists() else set()
todo = [str(e["pmid"]) for e in next_pending(Path("pipeline/state"), 10**6, tier=t, primary=True)
        if str(e["pmid"]) not in done]
print(" ".join(todo[:n]))
EOF
}

# The same PMID list is fetched, then read: `--next` means different things to fetch-texts
# (the first N) and llm_extract (N beyond those already read), so it is not used here.
# An article whose text cannot be fetched is read once, errors "not cached", and is not retried.
{
  echo "== $(date -Is) start, $MODEL, GPU 0"
  for T in 1 2; do
    RUN=all_tier$T
    while PMIDS=$(chunk $T $CHUNK) && [ -n "$PMIDS" ]; do
      echo "== $(date -Is) tier $T, $(wc -w <<<"$PMIDS") articles"
      python3 pipeline/cli.py fetch-texts --pmids $PMIDS
      nice -n 10 python3 pipeline/prototype/llm_extract.py run --think --model "$MODEL" \
        --pmids $PMIDS --run "$RUN"
    done
  done
  echo "== $(date -Is) end"
} >>"$LOG" 2>&1
