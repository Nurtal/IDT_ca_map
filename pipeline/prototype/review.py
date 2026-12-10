"""PROTOTYPE — review the local model's records before they enter data/raw.

  python3 pipeline/prototype/review.py build            # -> review/queue.jsonl (indexed, core pairs out)
  python3 pipeline/prototype/review.py show A B         # print records A..B-1 for reading
  python3 pipeline/prototype/review.py apply OUT.jsonl  # decided keeps/fixes -> data/raw/OUT.jsonl

Decisions live in review/decisions.txt, one line per record:
  <idx> k                      keep as is
  <idx> d <reason>             drop
  <idx> f key=value [key=value]  keep with fixes (source, target, type, species_context);
                                 value may use _ for spaces
"""
import json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
D = ROOT / "pipeline/state/llm"
RV = D / "review"
RUNS = ["run_20261124", "all_tier1", "all_tier2"]
CORE = {"STIM1", "STIM2", "ORAI1", "ORAI2", "ORAI3", "TRPC1"}


def build():
    out = []
    for run in RUNS:
        for line in (D / run / "records.jsonl").open():
            r = json.loads(line)
            if {r["source"], r["target"]} <= CORE:
                continue
            r["run"] = run
            r["idx"] = len(out)
            out.append(r)
    with (RV / "queue.jsonl").open("w") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(len(out), "records to review")


def load():
    return [json.loads(l) for l in (RV / "queue.jsonl").open()]


def show(a, b):
    last = None
    dec = decisions() if (RV / "decisions.txt").exists() else {}
    for r in load()[a:b]:
        if r["idx"] in dec:
            continue
        if r["pmid"] != last:
            print(f"\n## {r['pmid']} {r.get('first_author','')} {r.get('year','')} [{r['species_context']}]")
            last = r["pmid"]
        sw, tw = r.get("source_as_written", r["source"]), r.get("target_as_written", r["target"])
        names = f"{r['source']}({sw})" if sw != r["source"] else r["source"]
        namet = f"{r['target']}({tw})" if tw != r["target"] else r["target"]
        flag = " CHECK" if r.get("check_name") else ""
        print(f"{r['idx']} {names} {r['type']} {namet}{flag} | {r['sentence']}")


def decisions():
    dec = {}
    for line in (RV / "decisions.txt").open():
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        dec[int(parts[0])] = parts[1:]
    return dec


def apply(name):
    recs, dec = load(), decisions()
    kept = []
    for r in recs:
        d = dec.get(r["idx"])
        if not d or d[0] == "d":
            continue
        if d[0] == "f":
            for kv in d[1:]:
                k, v = kv.split("=", 1)
                r[k] = v.replace("_", " ") if k not in ("type", "species_context") else v
        for k in ("idx", "run", "sentence_id", "check_name", "source_as_written", "target_as_written"):
            r.pop(k, None)
        r["extractor"] = r.get("extractor", "qwen3.8") + "+claude-review"
        kept.append(r)
    with (ROOT / "data/raw" / name).open("w") as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    done = sum(1 for i in range(len(recs)) if i in dec)
    print(f"{done}/{len(recs)} decided, {len(kept)} kept -> data/raw/{name}")


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "build":
        build()
    elif cmd == "show":
        show(int(sys.argv[2]), int(sys.argv[3]))
    elif cmd == "apply":
        apply(sys.argv[2])
