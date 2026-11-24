#!/usr/bin/env python3
"""Old vs new definitions through the shortlist Nessie runs today (origin/dev code), no LLM.

Runs in a throwaway --network none container from nextseek-nextseek:latest with this checkout's
NessieAI mounted read-only over /app/NessieAI and the work folder at /work (scripts/run.sh).
It calls the product's own functions; only the full lexical ranking is replayed (lex_rank).

What Nessie does (vocabulary.resolve_vocabulary): shortlist_catalog
over MIN_SAMPLETYPES (no cut, k_st=None) and MIN_ASSAYS (k_a=75), where MIN_ASSAYS is the box's
dmac.internal_assays titles joined to the definitions (assay_catalog.min_assays), with the
SemanticIndex over the FULL catalogs, because dev and prod set SEMANTIC_SHORTLIST_ENABLED=1
(recorded "shortlist_diagnostics.enabled": true). The entity agent sees only that shortlist.

modes (env HARNESS_MODE):
  replay   the recorded production turns (/work/replay_turns.json) through the OLD catalogs;
           compares each turn's shortlist with what production recorded.
  compare  every question (/work/questions.json) through each version; writes results_<model><tag>.json.
env: HARNESS_MODEL (embedder), HARNESS_VERSIONS (default "old,new": the run/<dir> names; the first is
     the baseline), HARNESS_MIN_K / HARNESS_RATIO / HARNESS_MAX_K (cutoff), HARNESS_TAG (file suffix).
"""
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from chat_nextseek.helpers.tools import catalog_match as cm
from chat_nextseek.helpers.tools import catalog_semantic as cs
from chat_nextseek import assay_catalog
from chat_nextseek.vocabulary import SHORTLIST_SAMPLETYPES, SHORTLIST_ASSAYS

WORK = Path("/work")
RUN = WORK / "run"
MODE = os.environ.get("HARNESS_MODE", "compare")
MODEL = os.environ.get("HARNESS_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
SLUG = MODEL.split("/")[-1]
RATIO = float(os.environ.get("HARNESS_RATIO", "0.7"))
MIN_K = int(os.environ.get("HARNESS_MIN_K", "10"))
MAX_K = int(os.environ.get("HARNESS_MAX_K", "80"))
TAG = os.environ.get("HARNESS_TAG", "")
VERSIONS = tuple(os.environ.get("HARNESS_VERSIONS", "old,new").split(",")) if MODE == "compare" else ("old",)


def load(p):
    return json.loads(Path(p).read_text())


class _Cur:
    def __init__(self, titles): self.t = titles
    def execute(self, sql): assert sql == assay_catalog.SQL, sql
    def fetchall(self): return [(t,) for t in self.t]


class _Conn:
    def __init__(self, titles): self.t = titles
    def cursor(self): return _Cur(self.t)
    def close(self): pass


def served_assays(ver, committed, titles):
    """The real assay_catalog.min_assays over a fake connection that returns this box's titles."""
    cfg = SimpleNamespace(MYSQL_HOST_PROD=ver, MYSQL_PORT="", MYSQL_USER="",
                          _connect_db=lambda env="prod": _Conn(titles))
    return assay_catalog.min_assays(cfg, committed)


def lex_rank(q, items, doc_fn, code_key):
    """A replay of _legacy_shortlist_one's scoring over every row (catalog_match.py)."""
    q_norm, q_tokens = cm._norm_text(q), cm._tokenize(q)
    if not q_norm:
        return [(False, 0.0, it) for it in items]
    scored = []
    for item in items:
        doc, doc_tokens = doc_fn(item)
        doc_norm = cm._norm_text(doc)
        overlap = 0.0
        if q_tokens and doc_tokens:
            overlap = (len(q_tokens & doc_tokens) / max(len(q_tokens), 1)) * 100.0
        bonus, hit = 0.0, False
        if code_key:
            code = (item.get(code_key) or "").lower()
            if code:
                plain = code.replace(".", "")
                if code in q_norm or plain in q_norm.replace(" ", ""):
                    bonus += 35.0; hit = True
                if code in q_tokens or plain in q_tokens:
                    bonus += 15.0; hit = True
        scored.append((hit, cm._score_pair(q_norm, doc_norm, overlap, bonus), item))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return scored


def build(ver, encoder):
    d = RUN / ver
    c = {k: load(d / f) for k, f in (("full_st", "sampletypes_db.json"), ("min_st", "min_sampletypes_db.json"),
                                       ("full_as", "assays_db.json"), ("committed_as", "min_assays_db.json"),
                                       ("titles", "served_titles.json"))}
    c["min_as"] = served_assays(ver, c["committed_as"], c["titles"])
    cache = WORK / "cache" / SLUG / ver
    c["st_idx"] = cs.SemanticIndex(c["full_st"], "sampletypes", cs.doc_sampletype,
                                   lambda x: x.get("SampleType", ""), cache, MODEL, encoder=encoder)
    c["as_idx"] = cs.SemanticIndex(c["full_as"], "assays", cs.doc_assay,
                                   lambda x: x.get("Name", ""), cache, MODEL, encoder=encoder)
    assert c["st_idx"].ready and c["as_idx"].ready, (c["st_idx"].fail_reason, c["as_idx"].fail_reason)
    return c


def run_one(q, c):
    st, a, diag = cm.shortlist_catalog(q, c["min_st"], c["min_as"], SHORTLIST_SAMPLETYPES, SHORTLIST_ASSAYS,
                                       sampletype_index=c["st_idx"], assay_index=c["as_idx"],
                                       ratio=RATIO, min_k=MIN_K, max_k=MAX_K)
    st_all = lex_rank(q, c["min_st"], cm._doc_from_sampletype, "SampleType")
    a_all = lex_rank(q, c["min_as"], cm._doc_from_assay, None)
    sem_st = [x[0]["SampleType"] for x in c["st_idx"].query(q, top_n=len(c["full_st"]))]
    sem_a = [x[0]["Name"] for x in c["as_idx"].query(q, top_n=len(c["full_as"]))]
    return {
        "enabled": diag.get("enabled"), "fallback": diag.get("fallback_reason"),
        "st": [x["SampleType"] for x in st], "assays": [x["Name"] for x in a],
        "lex_st": [x[2]["SampleType"] for x in st_all], "lex_a": [x[2]["Name"] for x in a_all],
        "sem_st": sem_st, "sem_a": sem_a,
        "st_ranks": diag.get("sampletype_ranks"), "assay_ranks": diag.get("assay_ranks"),
    }


def main():
    t0 = time.time()
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL)
    enc = lambda texts: model.encode(texts, convert_to_numpy=True, show_progress_bar=False)
    cat = {v: build(v, enc) for v in VERSIONS}
    trunc = {}
    for v in VERSIONS:
        trunc[v] = {}
        for kind, rows, fn in (("sampletypes", cat[v]["full_st"], cs.doc_sampletype), ("assays", cat[v]["full_as"], cs.doc_assay)):
            lens = [len(model.tokenizer(fn(r), add_special_tokens=True)["input_ids"]) for r in rows]
            trunc[v][kind] = {"rows": len(rows), "over_limit": sum(1 for n in lens if n > model.max_seq_length),
                              "median_tokens": sorted(lens)[len(lens) // 2], "max_tokens": max(lens),
                              "over_ids": [(r.get("SampleType") or r.get("Name")) for r, n in zip(rows, lens) if n > model.max_seq_length]}
    meta = {"model": MODEL, "max_seq_length": model.max_seq_length, "ratio": RATIO, "min_k": MIN_K, "max_k": MAX_K,
            "k_st": SHORTLIST_SAMPLETYPES, "k_a": SHORTLIST_ASSAYS, "truncation": trunc,
            "catalog_rows": {v: {k: len(cat[v][k]) for k in ("min_st", "full_st", "min_as", "full_as")} for v in VERSIONS}}
    out = []
    if MODE == "replay":
        for t in load(WORK / "replay_turns.json"):
            r = run_one(t["q"], cat["old"])
            rec = t["shortlist"]
            sem_eq = {kind: sum(1 for k, v in (rec.get(f"{kind}_ranks") or {}).items()
                                if (r[f"{kind}_ranks"] or {}).get(k, {}).get("sem") == v.get("sem"))
                      for kind in ("st", "assay")}
            out.append({"task": t["task"], "run": t["run"], "q": t["q"],
                        "st_equal": r["st"] == rec["st"], "assays_equal": r["assays"] == rec["assays"],
                        "st_set_equal": set(r["st"]) == set(rec["st"] or []),
                        "assays_set_equal": set(r["assays"]) == set(rec["assays"] or []),
                        "n": [len(r["st"]), len(rec["st"] or []), len(r["assays"]), len(rec["assays"] or [])],
                        "sem_rank_matches": sem_eq,
                        "sem_rank_items": {k: len(rec.get(f"{k}_ranks") or {}) for k in ("st", "assay")},
                        "only_replay": [sorted(set(r["st"]) - set(rec["st"] or [])), sorted(set(r["assays"]) - set(rec["assays"] or []))],
                        "only_recorded": [sorted(set(rec["st"] or []) - set(r["st"])), sorted(set(rec["assays"] or []) - set(r["assays"]))]})
        name = f"replay_{SLUG}{TAG}.json"
    else:
        for qrow in load(WORK / "questions.json")["questions"]:
            row = {"id": qrow["id"], "query": qrow["query"]}
            for v in VERSIONS:
                row[v] = run_one(qrow["query"], cat[v])
            out.append(row)
        name = f"results_{SLUG}{TAG}.json"
    meta["seconds"] = round(time.time() - t0, 1)
    meta["rows"] = len(out)
    (WORK / name).write_text(json.dumps({"meta": meta, "rows": out}) + "\n")
    print(json.dumps({k: meta[k] for k in ("model", "rows", "seconds", "catalog_rows")}))
    if MODE == "replay":
        n = len(out)
        print(json.dumps({"turns": n, "st_exact": sum(r["st_equal"] for r in out), "st_set": sum(r["st_set_equal"] for r in out),
                          "assays_exact": sum(r["assays_equal"] for r in out), "assays_set": sum(r["assays_set_equal"] for r in out),
                          "sem_rank_match": [sum(r["sem_rank_matches"]["st"] for r in out), sum(r["sem_rank_items"]["st"] for r in out),
                                             sum(r["sem_rank_matches"]["assay"] for r in out), sum(r["sem_rank_items"]["assay"] for r in out)]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
