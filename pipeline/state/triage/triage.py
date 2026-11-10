"""Rank pending tier-0 primary articles by sentences pairing an anchor with another named gene.

usage: python3 triage.py N  -> prints "pmid score genes" for the next N pending articles
"""
import json
import re
import sys

sys.path.insert(0, "/home/drfox/workspace/IDT_ca_map/pipeline")
from camap.nodes import Resolver, load_config  # noqa: E402
from camap.pubtator import PubTator  # noqa: E402

ROOT = "/home/drfox/workspace/IDT_ca_map"
pt = PubTator(ROOT + "/pipeline/cache")
res = Resolver(ROOT + "/pipeline/cache", load_config())
ANCHOR = re.compile(r"\b(STIM1|Stim1|ORAI1|Orai1|ORAI-1|Orai-1|CRACM1|TRPC1|Trpc1|STING1?|TMEM173)\b")
BORING = {"STIM1", "ORAI1", "TRPC1", "STING1", "STIM2", "ORAI2", "ORAI3", "TRPC3", "TRPC4", "TRPC5",
          "TRPC6", "TRPC7", "ATP2A2", "ATP2A1", "ATP2A3", "ITPR1", "ITPR2", "ITPR3", "CALM1",
          "GAPDH", "ACTB", "NFATC1", "NFATC2", "NFATC3", "SARAF"}
STOP = {"SOCE", "CRAC", "SOC", "SOCC", "ATP", "DNA", "RNA", "ROS", "PCR", "SKF", "APB", "BTP2", "TG",
        "CPA", "EGTA", "BAPTA", "NFAT", "ICRAC", "IP3", "IP3R", "SERCA", "PMCA", "NCX", "PKC", "PKA",
        "CAD", "SOAR", "SAM", "CC1", "TM1", "TM4", "WT", "KO", "KD", "HEK", "CHO", "MEF", "LPS",
        "TNF", "ER", "PM", "STIM", "ORAI", "TRPC", "TRP", "OASF", "CMD", "CAR", "CAM", "FRET", "GFP",
        "YFP", "CFP", "RFP", "FLAG", "MYC", "HA", "SIRNA", "SHRNA", "TAM", "STRMK", "SCID", "MRNA",
        "GO", "AKT", "ERK", "MAPK", "JNK", "AMPK", "MTOR", "NF", "II", "III", "IV", "CI", "SD",
        "SEM", "CI", "NS", "PBS", "BSA", "DMSO", "FBS", "MRI", "CT", "AD", "PD", "HD", "MS", "RA",
        "CF", "PH", "CA2", "CA1", "CA3", "NOVA2", "MFAP1", "FAU", "SDS", "WDTC1", "SAMD4A", "DYM", "SIM2", "MUC7", "EBP", "ARC", "TUB", "SCP2", "NES", "CNBP", "GAS1", "STAP2", "CAT", "COMP", "CRP", "ARSA", "DCT", "SST", "MAP2", "CAD", "TNMD", "PRIM1", "BCR", "ACP5", "SNAP25", "CDK17", "CD4", "CD8A", "MAPK3", "MAPK1", "HPRT1", "GFAP", "LAMP1", "CALR", "HSPA5", "TFPI", "UNC93B1", "MT-CO2", "AIF1", "ATP5F1A", "DMD", "AML", "CRC", "HCC", "NSCLC", "TNBC", "OSCC", "ESCC", "PCA", "BC", "GC",
        "MCF", "ATRA", "MAM", "MCS", "CEU", "TA", "TT", "SR", "VSMC", "HUVEC", "EC", "T", "B", "NK"}
TOKEN = re.compile(r"\b[A-Za-z][A-Za-z0-9-]{1,10}\b")
SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])|\n+")


def score(pmid):
    try:
        text = pt.document(pmid)["text"]
    except Exception:
        return 0, set()
    genes, hits = set(), 0
    for s in SPLIT.split(text):
        if len(s) > 600 or not ANCHOR.search(s):
            continue
        found = set()
        for tok in TOKEN.findall(s):
            up = tok.upper().replace("-", "")
            if up in STOP or len(up) < 3 or not any(c.isalpha() for c in up):
                continue
            if not (tok.isupper() or tok[0].isupper() and any(c.isdigit() for c in tok)):
                continue
            sym = res.resolve(up)
            if sym in res.genes and sym not in BORING:
                found.add(sym)
        if found:
            hits += 1
            genes |= found
    return hits, genes


queue = [json.loads(l) for l in open(ROOT + "/pipeline/state/queue.jsonl")]
n = int(sys.argv[1])
rows = [q for q in queue if q.get("status") == "pending" and q.get("tier") == 0 and not q.get("review")][:n]
for q in rows:
    h, g = score(q["pmid"])
    g={x for x in g if not x.startswith(("RPS","RPL","LINC","MIR"))}
    print(q["pmid"], len(g), " ".join(sorted(g))[:200])
