#!/usr/bin/env python3
"""Score old vs new shortlists per question and trace each change to a definition row.

usage: analyze.py <work dir> <results_<model>.json> [<edits dir>]
Reads <work>/questions.json, <work>/recorded_all.json, <work>/run/{old,new}/; writes
<work>/analysis_<model>.json and prints the summary.

Labels (what should reach the entity agent):
  gold    pass_criteria entity_sampletype_codes `contains` (corpus and case files)
  silver  an assay whose served title or alternative name appears in the question
  prod    what production's entity agent actually picked for the same question (recorded turns,
          shortlist on); a pick can come from post-model rules, so compare old vs new, not absolute
"in" means the item is in the hybrid shortlist the entity agent is given.
"""
import collections, json, os, re, sys
NEW = os.environ.get("NEW_VERSION", "new")  # the run/<dir> and results key of the new arm
from pathlib import Path


def norm(q):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (q or "").lower())).strip()


def main():
    work, res_path = Path(sys.argv[1]), Path(sys.argv[2])
    edits_dir = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    res = json.loads(res_path.read_text())
    qs = {q["id"]: q for q in json.loads((work / "questions.json").read_text())["questions"]}
    cat = {v: {k: json.loads((work / "run" / v / f).read_text()) for k, f in
               (("st", "sampletypes_db.json"), ("as", "assays_db.json"), ("titles", "served_titles.json"))}
           for v in ("old", NEW)}
    cat["new"] = cat.pop(NEW) if NEW != "new" else cat["new"]

    # what changed per row
    def st_txt(r): return (r.get("Name"), r.get("Description"), r.get("Tags"), r.get("Clade"),
                           json.dumps([r.get(k) for k in ("Parent_SampleTypes", "Child_SampleTypes", "Associated Assay Parents", "Associated Assay Children")]))
    def as_txt(r): return (r.get("Description"), r.get("Tags"), r.get("Alternative Assay Names"),
                           json.dumps([r.get(k) for k in ("Critical Attributes", "Required Parent Sample Types", "Optional Parent Sample Types", "Children Sample Types", "Parent Clade Type", "Child Clade Type", "AssociatedRepository")]))
    old_st = {r["SampleType"]: st_txt(r) for r in cat["old"]["st"]}
    old_as = {r["Name"].casefold(): as_txt(r) for r in cat["old"]["as"]}
    status = {}
    for r in cat["new"]["st"]:
        k = r["SampleType"]
        status[("st", k)] = "new row" if k not in old_st else ("edited" if old_st[k] != st_txt(r) else "unchanged")
    for r in cat["new"]["as"]:
        k = r["Name"].casefold()
        status[("as", k)] = "new row" if k not in old_as else ("edited" if old_as[k] != as_txt(r) else "unchanged")
    bullets = collections.defaultdict(set)
    actions = collections.defaultdict(set)
    if edits_dir:
        for f in sorted(edits_dir.glob("*.json")):
            d = json.loads(f.read_text())
            if not (isinstance(d, list) and d and isinstance(d[0], dict) and "key" in d[0]):
                continue
            for e in d:
                kind = "st" if e.get("table") == "sample_types" else "as"
                key = e["key"] if kind == "st" else e["key"].casefold()
                bullets[(kind, key)].update(e.get("bullets") or [])
                actions[(kind, key)].add(e.get("action"))

    def tag(kind, name):
        key = name if kind == "st" else name.casefold()
        s = status.get((kind, key), "not in new")
        b = sorted(bullets.get((kind, key), []), key=lambda x: (len(x), x))
        a = sorted(x for x in actions.get((kind, key), []) if x)
        return {"item": name, "row": s, "action": a, "bullets": b}

    # silver phrases: served titles and their alternative names, both versions
    phrases = collections.defaultdict(set)
    for v in ("old", "new"):
        served = {t.casefold(): t for t in cat[v]["titles"]}
        for r in cat[v]["as"]:
            t = served.get(r["Name"].casefold())
            if not t:
                continue
            for ph in [r["Name"]] + [x for x in (r.get("Alternative Assay Names") or "").split(",") if x.strip()]:
                n = norm(ph)
                if len(n) >= 3:
                    phrases[n].add(t)
        for t in cat[v]["titles"]:
            if len(norm(t)) >= 3:
                phrases[norm(t)].add(t)

    def silver(q):
        qn = " " + norm(q) + " "
        return sorted({t for ph, ts in phrases.items() if re.search(r"(?<![a-z0-9])" + re.escape(ph) + r"s?(?![a-z0-9])", qn) for t in ts})

    # production's recorded picks per normalized question
    picks = collections.defaultdict(lambda: {"st": set(), "as": set(), "runs": set()})
    for r in json.loads((work / "recorded_all.json").read_text()):
        if r["instance"] != "prod" or not r.get("q"):
            continue
        p = picks[norm(r["q"])]
        p["runs"].add(r["run"].split("/")[1])
        for x in r["entity_st"]:
            p["st"].add(x.get("code") if isinstance(x, dict) else x)
        for x in r["entity_assays"]:
            p["as"].add(x.get("name") if isinstance(x, dict) else x)

    rows = []
    for r in res["rows"]:
        q = qs[r["id"]]
        o, n = r["old"], r[NEW]
        gold = sorted({pc["value"] for pc in q["pass_criteria"] if pc.get("field") == "entity_sampletype_codes"
                       and pc.get("op") == "contains" and isinstance(pc.get("value"), str)})
        pk = picks.get(q["norm"])
        labels = {"gold_st": gold, "silver_as": silver(q["query"]),
                  "prod_st": sorted(x for x in (pk["st"] if pk else []) if x),
                  "prod_as": sorted(x for x in (pk["as"] if pk else []) if x)}
        checks = []
        for lab, items in labels.items():
            kind = "st" if lab.endswith("_st") else "as"
            sl_o, sl_n = (o["st"], n["st"]) if kind == "st" else (o["assays"], n["assays"])
            sem_o, sem_n = (o["sem_st"], n["sem_st"]) if kind == "st" else (o["sem_a"], n["sem_a"])
            lex_o, lex_n = (o["lex_st"], n["lex_st"]) if kind == "st" else (o["lex_a"], n["lex_a"])
            pos = lambda lst, x: (lst.index(x) + 1) if x in lst else None
            for it in items:
                checks.append({"label": lab, "item": it,
                               "in_old": it in sl_o, "in_new": it in sl_n,
                               "pos_old": pos(sl_o, it), "pos_new": pos(sl_n, it),
                               "sem_old": pos(sem_o, it), "sem_new": pos(sem_n, it),
                               "lex_old": pos(lex_o, it), "lex_new": pos(lex_n, it),
                               "in_catalog_new": it in (lex_n + sem_n)})
        ent_st = [tag("st", x) for x in n["st"] if x not in o["st"]]
        left_st = [tag("st", x) for x in o["st"] if x not in n["st"]]
        ent_as = [tag("as", x) for x in n["assays"] if x not in o["assays"]]
        left_as = [tag("as", x) for x in o["assays"] if x not in n["assays"]]
        rows.append({"id": r["id"], "query": q["query"], "kinds": q["kinds"], "sources": q["sources"][:4],
                     "headline": bool({"corpus", "user_questions"} & set(q["kinds"])),
                     "prod_runs": sorted(pk["runs"]) if pk else [],
                     "n": {"st": [len(o["st"]), len(n["st"])], "as": [len(o["assays"]), len(n["assays"])]},
                     "checks": checks,
                     "st_set_changed": set(o["st"]) != set(n["st"]), "as_set_changed": set(o["assays"]) != set(n["assays"]),
                     "entered_st": ent_st, "left_st": left_st, "entered_as": ent_as, "left_as": left_as,
                     "fallback": [o["fallback"], n["fallback"]]})

    def summ(sel):
        out = {"questions": len(sel)}
        for lab in ("gold_st", "silver_as", "prod_st", "prod_as"):
            cs = [c for r in sel for c in r["checks"] if c["label"] == lab]
            out[lab] = {"checks": len(cs), "in_old": sum(c["in_old"] for c in cs), "in_new": sum(c["in_new"] for c in cs),
                        "lost": sum(c["in_old"] and not c["in_new"] for c in cs), "gained": sum(c["in_new"] and not c["in_old"] for c in cs),
                        "sem_better3": sum(1 for c in cs if c["sem_old"] and c["sem_new"] and c["sem_new"] <= c["sem_old"] - 3),
                        "sem_worse3": sum(1 for c in cs if c["sem_old"] and c["sem_new"] and c["sem_new"] >= c["sem_old"] + 3)}
        out["st_set_changed"] = sum(r["st_set_changed"] for r in sel)
        out["as_set_changed"] = sum(r["as_set_changed"] for r in sel)
        out["any_set_changed"] = sum(r["st_set_changed"] or r["as_set_changed"] for r in sel)
        med = lambda xs: sorted(xs)[len(xs) // 2] if xs else None
        out["median_size"] = {"st": [med([r["n"]["st"][0] for r in sel]), med([r["n"]["st"][1] for r in sel])],
                              "as": [med([r["n"]["as"][0] for r in sel]), med([r["n"]["as"][1] for r in sel])]}
        cnt = collections.Counter()
        for r in sel:
            for k in ("entered_st", "entered_as", "left_st", "left_as"):
                for t in r[k]:
                    cnt[(k, t["row"])] += 1
        out["moves_by_row_status"] = {f"{a}|{b}": v for (a, b), v in sorted(cnt.items())}
        return out

    summary = {"model": res["meta"]["model"], "meta": res["meta"],
               "headline": summ([r for r in rows if r["headline"]]), "all": summ(rows)}
    # which rows moved most questions
    mv = collections.Counter(); info = {}
    for r in [x for x in rows if x["headline"]]:
        for k in ("entered_st", "entered_as", "left_st", "left_as"):
            for t in r[k]:
                mv[(k, t["item"])] += 1; info[t["item"]] = t
    summary["top_movers_headline"] = [{"move": k, "item": it, "questions": c, "row": info[it]["row"], "bullets": info[it]["bullets"],
                              "action": info[it]["action"]} for (k, it), c in mv.most_common(40)]
    out = work / f"analysis_{res['meta']['model'].split('/')[-1]}{'' if NEW == 'new' else '_' + NEW}.json"
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=1) + "\n")
    print(json.dumps({k: summary[k] for k in ("headline", "all")}, indent=1))


if __name__ == "__main__":
    main()
