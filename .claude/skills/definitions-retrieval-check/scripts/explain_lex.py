#!/usr/bin/env python3
"""For each labelled entity that left (or joined) the shortlist: the question words its row matched, old vs new.
usage: explain_lex.py <work dir> <analysis_<model>.json> <catalog_match.py>"""
import importlib.util, json, sys
from pathlib import Path
from rapidfuzz import fuzz
w, an, cmp = Path(sys.argv[1]), json.load(open(sys.argv[2])), sys.argv[3]
spec = importlib.util.spec_from_file_location("cm", cmp); cm = importlib.util.module_from_spec(spec); spec.loader.exec_module(cm)
cat = {v: {"st": {r["SampleType"]: r for r in json.load(open(w / f"run/{v}/min_sampletypes_db.json"))},
           "as": {r["Name"].casefold(): r for r in json.load(open(w / f"run/{v}/min_assays_db.json"))}} for v in ("old", "new")}
out = []
for r in an["rows"]:
    for c in r["checks"]:
        if c["in_old"] == c["in_new"]:
            continue
        kind = "st" if c["label"].endswith("_st") else "as"
        q = r["query"]; qt = cm._tokenize(q); res = {}
        for v in ("old", "new"):
            row = cat[v][kind].get(c["item"] if kind == "st" else c["item"].casefold())
            if not row:
                res[v] = None; continue
            doc, toks = (cm._doc_from_sampletype if kind == "st" else cm._doc_from_assay)(row)
            base = fuzz.token_set_ratio(cm._norm_text(q), cm._norm_text(doc))
            res[v] = {"score": round(base * .6 + len(qt & toks) / len(qt) * 40, 1), "matched": sorted(qt & toks)}
        lost = sorted(set(res["old"]["matched"]) - set(res["new"]["matched"])) if res["old"] and res["new"] else None
        won = sorted(set(res["new"]["matched"]) - set(res["old"]["matched"])) if res["old"] and res["new"] else None
        out.append({"q": q, "item": c["item"], "label": c["label"], "dir": "lost" if c["in_old"] else "gained",
                    "lex": [c["lex_old"], c["lex_new"]], "sem": [c["sem_old"], c["sem_new"]],
                    "score": [res["old"] and res["old"]["score"], res["new"] and res["new"]["score"]],
                    "words_dropped": lost, "words_added": won})
for o in out:
    print(o["dir"], o["label"], o["item"], "lex", o["lex"], "sem", o["sem"], "score", o["score"], "dropped", o["words_dropped"], "added", o["words_added"], "|", o["q"][:60])
