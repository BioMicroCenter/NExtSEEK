#!/usr/bin/env python3
"""Did a code change (matching, filters, embedder) make Nessie's shortlists better? The release gate.

usage: compare_code.py <work dir> <before.json> <after.json> [--accepted accepted.json]

<before.json>, <after.json>  two harness results over the SAME definitions, one per checkout:
    HARNESS_REPO=<old checkout> bash run.sh <work> minilm -e HARNESS_VERSIONS=new -e HARNESS_TAG=_before
    bash run.sh <work> minilm -e HARNESS_VERSIONS=new -e HARNESS_TAG=_after
--accepted  {"<question>": {"<code or assay>": "<why losing it is right>"}}: losses a person has read and explained.

Labels are analyze.py's: gold sample types (pass criteria), assays named in the question, production's own picks.
They cannot see a row nobody labelled, so rows that were offered before and now never are count too, except a retired
row whose replacement the box serves (those are hidden on purpose, and printed as HIDDEN).
Exit 1 when a labelled item leaves the shortlist and is not in --accepted, when a row vanishes from every shortlist,
or when more is lost than gained.
"""
import argparse, collections, json, re, statistics, sys
from pathlib import Path


def norm(q):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (q or "").lower())).strip()


def labels(work, version):
    """[(question, {(kind, item)})]: what should reach the entity agent."""
    load = lambda p: json.loads((work / p).read_text())
    served = {t.casefold(): t for t in load(f"run/{version}/served_titles.json")}
    phrases = collections.defaultdict(set)
    for t in served.values():
        phrases[norm(t)].add(t)
    for r in load(f"run/{version}/assays_db.json"):
        t = served.get(r["Name"].casefold())
        for p in (r.get("Alternative Assay Names") or "").split(",") if t else ():
            phrases[norm(p)].add(t)
    named = [(re.compile(rf"(?<![a-z0-9]){re.escape(p)}s?(?![a-z0-9])"), ts) for p, ts in phrases.items() if len(p) >= 3]
    picks = collections.defaultdict(set)
    for r in load("recorded_all.json"):
        if r["instance"] == "prod" and r.get("q"):
            for kind, key, field in (("st", "entity_st", "code"), ("assays", "entity_assays", "name")):
                picks[norm(r["q"])] |= {(kind, x.get(field) if isinstance(x, dict) else x) for x in r[key]}
    out = []
    for q in load("questions.json")["questions"]:
        want = {("st", p["value"]) for p in q["pass_criteria"] if p.get("field") == "entity_sampletype_codes"
                and p.get("op") == "contains" and isinstance(p.get("value"), str)}
        want |= {("assays", t) for p, ts in named if p.search(norm(q["query"])) for t in ts}
        out.append((q["query"], {w for w in want | picks.get(norm(q["query"]), set()) if w[1]}))
    return out


def vanished(work, version, before, after):
    """[(kind, row, replacement or None)]: rows offered to some question before and to none after. The replacement is
    the live row a retired row's own text gives, read here and not through the product, so a matcher that hides the
    wrong row is seen."""
    load = lambda f: json.loads((work / f"run/{version}/{f}").read_text())
    served = {t.casefold() for t in load("served_titles.json")}
    out = []
    for kind, key, rows in (("st", "SampleType", load("min_sampletypes_db.json")),
                            ("assays", "Name", [r for r in load("min_assays_db.json") if r["Name"].casefold() in served])):
        text = {r[key].casefold(): (r.get("Description") or "") for r in rows}
        retired = {i: re.match(r"\s*retired\s*:\s*use\s+(.+?)(?:\.\s|\.?\s*$)", d, re.I | re.S) for i, d in text.items()}
        live = {i for i, m in retired.items() if not m}
        offered = lambda d: {x.casefold() for r in d.values() for x in r[kind]}
        for i in sorted(offered(before) - offered(after)):
            named = retired.get(i) and {n.strip().casefold() for n in [retired[i][1], *re.split(r"\s+or\s+", retired[i][1])]}
            out.append((kind, i, next(iter(sorted((named or set()) & live)), None)))
    return out


def shortlists(path):
    doc = json.loads(Path(path).read_text())
    version = next(k for k in doc["rows"][0] if k not in ("id", "query"))
    rows = {r["query"]: r[version] for r in doc["rows"]}
    off = sum(r.get("enabled") is not True for r in rows.values())
    if off:
        sys.exit(f"{path}: {off} questions ran without the embedding index; the run says nothing about production")
    return version, rows, {k: doc["meta"].get(k) for k in ("model", "ratio", "min_k", "max_k", "k_st", "k_a")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("work", type=Path); ap.add_argument("before"); ap.add_argument("after"); ap.add_argument("--accepted")
    a = ap.parse_args()
    (version, before, setup), (version_after, after, setup_after) = shortlists(a.before), shortlists(a.after)
    if version != version_after or before.keys() != after.keys():
        sys.exit("the two results hold different definitions or questions: rerun both on the same work folder")
    accepted = json.loads(Path(a.accepted).read_text()) if a.accepted else {}
    checks = [(q, k, x) for q, want in labels(a.work, version) for k, x in sorted(want)]
    was = {c for c in checks if c[2] in before[c[0]][c[1]]}
    now = {c for c in checks if c[2] in after[c[0]][c[1]]}
    lost, gained = [c for c in checks if c in was - now], [c for c in checks if c in now - was]
    unexplained = [c for c in lost if not accepted.get(c[0], {}).get(c[2])]
    for word, items in (("GAINED", gained), ("LOST", lost)):
        for q, _, x in items:
            print(f"{word:7}{x} | {q[:110]}" + (f" | accepted: {accepted[q][x]}" if (q, _, x) in lost and (q, _, x) not in unexplained else ""))
    left = vanished(a.work, version, before, after)
    gone = [x for _, x, use in left if use is None]
    for _, x, use in left:
        print(f"HIDDEN {x} | retired, replaced by {use}" if use else f"VANISHED {x} | offered before, now on no question's list")
    size = lambda d, k: statistics.median(len(r[k]) for r in d.values())
    print(json.dumps({"questions": len(before), "labelled items": len(checks), "on the list before": len(was),
                      "on the list after": len(now), "gained": len(gained), "lost": len(lost), "lost, not explained": len(unexplained), "vanished": len(gone), "hidden as retired": len(left) - len(gone), "setup": setup if setup == setup_after else [setup, setup_after],
                      "median list size (types, assays)": [[size(before, "st"), size(before, "assays")], [size(after, "st"), size(after, "assays")]]}, indent=1))
    ok = bool(checks) and not unexplained and not gone and len(gained) >= len(lost)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
