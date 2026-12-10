"""PROTOTYPE — a local model (Ollama) reads the queue's articles in place of Claude.

The model never writes a quote. It sees the title, the abstract and the article's numbered
candidate sentences (the ones `cli.py candidates` shows), and answers with records that point
at a sentence by number. The quote is then copied from the text by this script, so it is
verbatim by construction. Every record is checked before it is kept:

  - the sentence number exists, the type and species are in the schema;
  - both actors resolve to an HGNC gene or a configured metabolite;
  - one actor is an anchor, or both are seeds (the map's inclusion rule);
  - the sentence names both actors: the name the model copied must be in it. When that name is
    not an HGNC alias of the symbol the model chose (PKCdelta for PRKCD), the record is kept with
    "check_name": true — the mapping is the model's and wants a look.

Nothing here touches data/raw or the queue. A run writes, under pipeline/state/llm/<run>/:
  records.jsonl   raw records (the data/raw format) + "pmid", "extractor", "sentence_id"
  rejected.jsonl  what the checks refused, with the reason
  done.jsonl      one line per article read (pmid, n kept, n rejected, seconds, error)
A run resumes where it stopped: articles already in done.jsonl are skipped.

usage:
  python3 pipeline/prototype/llm_extract.py run  --next 50 [--tier 0] [--until 07:00] [--run NAME]
  python3 pipeline/prototype/llm_extract.py run  --pmids 123 456
  python3 pipeline/prototype/llm_extract.py eval --run NAME     # compare with Claude's records
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "pipeline"))
from camap.candidates import candidate_sentences  # noqa: E402
from camap.corpus import next_pending  # noqa: E402
from camap.nodes import Resolver, load_config  # noqa: E402
from camap.pubtator import PubTator  # noqa: E402
from camap.schema import LINK_TYPES, SPECIES_CONTEXTS  # noqa: E402
from camap.verify import _SENTENCE_SPLIT, quote_in  # noqa: E402

CACHE = ROOT / "pipeline" / "cache"
STATE = ROOT / "pipeline" / "state"
OLLAMA = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
MODEL = os.environ.get("CAMAP_LLM", "qwen3.8")
ASSAY = re.compile(r"(?i)co-?immunoprecipitat\w*|\bco-?IP\b|pull-?down|\bFRET\b|proximity ligation|"
                   r"co-?locali[sz]\w*|two-hybrid|interact\w*|associat\w*")

SYSTEM = """You extract molecular interactions from a biomedical article for a map of calcium signalling
around four anchor proteins: STIM1, ORAI1, TRPC1 and STING1.

Keep an interaction only when ALL of these hold:
- one actor is an anchor (STIM1, ORAI1, TRPC1, STING1) or both actors are among the seeds listed below;
- the other actor is a specific gene product (official HGNC symbol), not a drug, a process, a cell type,
  a disease, "SOCE", "Ca2+ influx" or a family name;
- the numbered sentence you cite states the interaction as a finding of this article (or of the cited
  work it summarises), names both actors, and is not a hypothesis, a question or a negative result;
- the link touches calcium signalling (entry, release, store depletion, channels, pumps, Ca2+-dependent
  signalling) or directly modulates an anchor.

Types (direction source -> target):
  activation, inhibition, physical_binding (undirected), phosphorylation, ubiquitination,
  translocation/trafficking (source moves target), expression_regulation_up,
  expression_regulation_down (source changes target's mRNA/protein level), coexpression,
  Ca2+_flux, unknown_regulation (an effect without sign).
species_context: in_vitro_human_cells (human cell lines/primary cells), human (patients, tissue),
  mouse, rat, other (another organism), unknown.

For each actor give the official HGNC symbol (Orai1 -> ORAI1, STING/TMEM173/MITA -> STING1,
PKCdelta -> PRKCD, Cav1.2 -> CACNA1C, IKCa -> KCNN4) and, in *_as_written, the name exactly as the
cited sentence spells it. A family name ("Orai channels", "TRPCs", "PKC") is not an actor.
Several records per article are fine (e.g. physical_binding and activation for the same pair, each
with its own sentence). Return {"records": []} when the article has nothing that fits — that is the
usual answer, do not stretch."""

RECORD_SCHEMA = {
    "type": "object",
    "properties": {"records": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "sentence_id": {"type": "integer"},
            "source": {"type": "string"},
            "source_as_written": {"type": "string"},
            "target": {"type": "string"},
            "target_as_written": {"type": "string"},
            "type": {"type": "string", "enum": sorted(LINK_TYPES)},
            "mechanism": {"type": "string"},
            "species_context": {"type": "string", "enum": sorted(SPECIES_CONTEXTS)},
            "justification": {"type": "string"},
        },
        "required": ["sentence_id", "source", "source_as_written", "target", "target_as_written", "type", "mechanism", "species_context",
                     "justification"],
    }}},
    "required": ["records"],
}


class Extractor:
    def __init__(self, model=MODEL, think=False, num_ctx=16384, limit=40):
        self.config = load_config()
        self.resolver, self.pt = Resolver(CACHE, self.config), PubTator(CACHE)
        self.anchors = set(self.config["anchors"])
        self.seeds = {s["symbol"] for s in self.config["seeds"]}
        self.anchor_names = [n for a in self.anchors for n in self.resolver.names(a)]
        self.seed_names = [n for s in self.seeds - self.anchors for n in self.resolver.names(s)]
        self.model, self.think, self.num_ctx, self.limit = model, think, num_ctx, limit

    # ---- prompt ----

    def sentences(self, doc):
        """The reading aid's candidates, plus anchor sentences reporting an assay of interaction
        that its verb list misses ("ORAI1 and CD20 co-immunoprecipitated")."""
        cands = [s for s, _ in candidate_sentences(doc, self.anchor_names, self.seed_names,
                                                   self.config["calcium_text_pattern"], self.limit)]
        anchor = re.compile(r"(?<![\w-])(?:" + "|".join(sorted(
            {re.escape(n) for n in self.anchor_names if len(n) >= 3}, key=len, reverse=True))
            + r")(?![\w-])", re.I)
        seen = set(cands)
        for s in _SENTENCE_SPLIT.split(doc["text"]):
            s = s.strip()
            if s not in seen and 30 <= len(s) <= 1500 and ASSAY.search(s) and anchor.search(s):
                seen.add(s)
                cands.append(s)
        return cands[:self.limit + 10]

    def prompt(self, doc, sentences):
        lines = doc["text"].split("\n")
        abstract = " ".join(l for l in lines[1:12] if len(l) > 40)[:3000]
        numbered = "\n".join(f"[{i}] {s}" for i, s in enumerate(sentences))
        seeds = ", ".join(sorted(self.seeds))
        return (f"Seeds: {seeds}\n\nTITLE: {doc['title']}\nABSTRACT: {abstract}\n\n"
                f"NUMBERED SENTENCES (cite these by number):\n{numbered}\n\n"
                "Return JSON {\"records\": [...]}.")

    def ask(self, prompt):
        body = {"model": self.model, "stream": False, "think": self.think, "format": RECORD_SCHEMA,
                "keep_alive": "10m",
                "options": {"temperature": 0, "num_ctx": self.num_ctx},
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": prompt}]}
        req = urllib.request.Request(OLLAMA + "/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=1800) as r:
            out = json.load(r)
        return json.loads(out["message"]["content"]).get("records", []), out

    # ---- checks ----

    def names_in(self, node, sentence):
        names = sorted({re.escape(n) for n in self.resolver.names(node) if n}, key=len, reverse=True)
        return bool(names) and re.search(r"(?<![\w-])(?:" + "|".join(names) + r")(?![\w-])",
                                         sentence, re.I) is not None

    def check(self, rec, sentences):
        i = rec.get("sentence_id")
        if not isinstance(i, int) or not 0 <= i < len(sentences):
            return "no such sentence"
        if rec["type"] not in LINK_TYPES:
            return "bad type"
        if rec["species_context"] not in SPECIES_CONTEXTS:
            return "bad species"
        src, tgt = (self.resolver.resolve(rec[k]) for k in ("source", "target"))
        for node in (src, tgt):
            if node not in self.resolver.genes and node not in self.resolver.metabolites:
                return f"not a gene: {node}"
        if src == tgt:
            return "self loop"
        if not ({src, tgt} & self.anchors or {src, tgt} <= self.seeds):
            return "no anchor"
        unsure = []
        for node, key in ((src, "source_as_written"), (tgt, "target_as_written")):
            if self.names_in(node, sentences[i]):
                continue
            written = (rec.get(key) or "").strip()
            if node in self.resolver.metabolites:  # "SOCE" is not Ca2+: metabolites by name only
                return f"{node} not named in sentence"
            if len(written) < 2 or written.casefold() not in sentences[i].casefold():
                return f"{node} not named in sentence"
            unsure.append(f"{written}={node}")
        rec["source"], rec["target"] = src, tgt
        rec["check_name"] = unsure
        return None

    # ---- one article ----

    def article(self, pmid):
        doc = self.pt.document(pmid)
        if doc is None:
            return None, [], [], {"error": "not cached"}
        sentences = self.sentences(doc)
        if not sentences:
            return doc, [], [], {"n_sentences": 0}
        records, raw = self.ask(self.prompt(doc, sentences))
        kept, rejected = [], []
        for rec in records:
            why = self.check(rec, sentences)
            if why:
                rejected.append({**rec, "pmid": pmid, "reason": why,
                                 "sentence": sentences[rec["sentence_id"]]
                                 if isinstance(rec.get("sentence_id"), int)
                                 and 0 <= rec["sentence_id"] < len(sentences) else ""})
                continue
            sentence = sentences[rec["sentence_id"]]
            assert quote_in(sentence, doc["text"])
            full = bool(doc.get("full_text")) and doc.get("pmcid")
            kept.append({
                "source": rec["source"], "target": rec["target"], "type": rec["type"],
                "mechanism": rec["mechanism"], "sentence": sentence,
                "source_kind": "pmc" if full else "pubmed",
                "ref": doc["pmcid"] if full else f"PMID:{pmid}",
                "doi": doc.get("doi") or "", "year": doc.get("year", ""),
                "first_author": doc.get("first_author", ""),
                "species_context": rec["species_context"], "justification": rec["justification"],
                "pmid": str(pmid), "extractor": self.model, "sentence_id": rec["sentence_id"],
                **({"check_name": rec["check_name"]} if rec["check_name"] else {}),
            })
        stats = {"n_sentences": len(sentences), "prompt_tokens": raw.get("prompt_eval_count"),
                 "output_tokens": raw.get("eval_count")}
        return doc, kept, rejected, stats


def unload(model):
    """Free the GPU at once instead of waiting for keep_alive."""
    body = json.dumps({"model": model, "keep_alive": 0}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(OLLAMA + "/api/generate", body), timeout=60)
    except OSError:
        pass


def past(until):
    if not until:
        return False
    h, m = map(int, until.split(":"))
    now = datetime.datetime.now()
    stop = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if stop < now - datetime.timedelta(hours=12):  # "07:00" said at 22:00 means tomorrow
        stop += datetime.timedelta(days=1)
    return now >= stop


def run(args):
    os.nice(10)
    out = STATE / "llm" / args.run
    out.mkdir(parents=True, exist_ok=True)
    done_path = out / "done.jsonl"
    done = {json.loads(l)["pmid"] for l in done_path.open()} if done_path.exists() else set()
    pmids = list(args.pmids or []) or [e["pmid"] for e in next_pending(
        STATE, args.next + len(done), tier=args.tier, primary=True)]
    todo = [p for p in pmids if str(p) not in done]
    ex = Extractor(model=args.model, think=args.think)
    print(f"{len(todo)} article(s) to read with {ex.model} -> {out.relative_to(ROOT)}", flush=True)
    try:
        for n, pmid in enumerate(todo, 1):
            if past(args.until):
                print(f"stopping: past {args.until}", flush=True)
                break
            t0 = time.time()
            try:
                _, kept, rejected, stats = ex.article(pmid)
            except Exception as e:  # one bad article must not end the night
                kept, rejected, stats = [], [], {"error": repr(e)[:300]}
            secs = round(time.time() - t0, 1)
            with (out / "records.jsonl").open("a") as f:
                for r in kept:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with (out / "rejected.jsonl").open("a") as f:
                for r in rejected:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with done_path.open("a") as f:
                f.write(json.dumps({"pmid": str(pmid), "kept": len(kept), "rejected": len(rejected),
                                    "seconds": secs, **stats}) + "\n")
            pairs = " ".join(f"{r['source']}-{r['type'][:4]}-{r['target']}" for r in kept)
            print(f"[{n}/{len(todo)}] {pmid} {secs}s kept {len(kept)} rej {len(rejected)} {pairs}",
                  flush=True)
    finally:
        unload(ex.model)


# ---- evaluation against Claude's own records ----

def gold_records(pt):
    """pmid -> {(source, target)} from Claude's literature batches in data/raw."""
    gold = {}
    for path in sorted((ROOT / "data" / "raw").glob("lit_*.jsonl")):
        for line in path.open():
            r = json.loads(line)
            ref = r["ref"]
            pmid = ref[5:] if ref.startswith("PMID:") else (pt.document(ref) or {}).get("pmid")
            if pmid:
                gold.setdefault(str(pmid), set()).add(frozenset((r["source"], r["target"])))
    return gold


def evaluate(args):
    out = STATE / "llm" / args.run
    ex = Extractor()
    gold = gold_records(ex.pt)
    done = [json.loads(l) for l in (out / "done.jsonl").open()]
    pred = {}
    for line in (out / "records.jsonl").open() if (out / "records.jsonl").exists() else []:
        r = json.loads(line)
        pred.setdefault(r["pmid"], set()).add(frozenset((r["source"], r["target"])))
    # pairs inside the SOCE core (STIM1-ORAI1...) are on the map many times over; Claude stopped
    # recording them, so they would count as false positives that are not errors
    core = {"STIM1", "STIM2", "ORAI1", "ORAI2", "ORAI3", "TRPC1"}
    tp = fp = fn = 0
    for d in done:
        p, g = ({x for x in s.get(d["pmid"], set()) if not x <= core} for s in (pred, gold))
        tp, fp, fn = tp + len(p & g), fp + len(p - g), fn + len(g - p)
        if p != g:
            show = lambda s: " ".join(sorted("-".join(sorted(x)) for x in s)) or "-"  # noqa: E731
            print(f"{d['pmid']}: both {show(p & g)} | qwen only {show(p - g)} | claude only {show(g - p)}")
    secs = sum(d["seconds"] for d in done)
    print(f"\n{len(done)} articles, {secs / len(done):.0f}s each. Pairs: {tp} agreed, "
          f"{fp} qwen only, {fn} claude only. Precision {tp / max(tp + fp, 1):.2f}, "
          f"recall {tp / max(tp + fn, 1):.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--pmids", nargs="*")
    r.add_argument("--next", type=int, default=0, help="the next N pending primary articles")
    r.add_argument("--tier", type=int, default=0)
    r.add_argument("--until", help="stop starting new articles after HH:MM")
    r.add_argument("--run", default=datetime.date.today().isoformat())
    r.add_argument("--model", default=MODEL)
    r.add_argument("--think", action="store_true", help="let the model reason first (slower)")
    e = sub.add_parser("eval")
    e.add_argument("--run", required=True)
    args = ap.parse_args()
    run(args) if args.cmd == "run" else evaluate(args)


if __name__ == "__main__":
    main()
