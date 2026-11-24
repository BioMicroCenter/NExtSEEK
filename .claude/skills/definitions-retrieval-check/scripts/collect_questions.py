#!/usr/bin/env python3
"""Every unique Nessie test question, deduplicated by normalized text.

usage: collect_questions.py <nessie_tests dir> <out.json> [cases files or dirs ...]
Sources: corpus.json (every turn of every variant), the user_questions*.json files beside it, and
any cases/probe JSON given (inline variants only). A question's labels (pass_criteria) are the union over every source that has it; every source id is listed.
"""
import json, re, sys
from pathlib import Path


def norm(q):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", q.lower())).strip()


def turns_of(doc):
    fams = doc.get("families") or {}
    fams = fams.values() if isinstance(fams, dict) else fams
    for fam in fams:
        for v in fam.get("variants") or []:
            for ti, t in enumerate(v.get("turns") or []):
                q = t.get("query")
                if isinstance(q, str) and q.strip():
                    yield v, ti, t


def main():
    nt, out = Path(sys.argv[1]), Path(sys.argv[2])
    srcs = [("corpus", nt / "corpus.json")] + [("user_questions", p) for p in sorted(nt.glob("user_questions*.json"))]
    for a in sys.argv[3:]:
        p = Path(a)
        files = sorted(p.rglob("*.json")) if p.is_dir() else [p]
        srcs += [("cases", f) for f in files if re.search(r"(cases|probe)[^/]*\.json$", f.name)]
    qs, per_src = {}, {}
    for kind, f in srcs:
        try:
            doc = json.loads(f.read_text())
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        for v, ti, t in turns_of(doc):
            n = norm(t["query"])
            if not n:
                continue
            per_src.setdefault(kind, set()).add(n)
            e = qs.setdefault(n, {"query": t["query"], "turn": ti, "label": t.get("label"),
                                  "pass_criteria": [],
                                  "status": v.get("status") or "active", "family": v.get("family"),
                                  "sources": []})
            for pc in t.get("pass_criteria") or []:  # labels: union across every source of the question
                if pc not in e["pass_criteria"]:
                    e["pass_criteria"].append(pc)
            sid = f"{kind}:{v.get('id')}:{ti}"
            if sid not in e["sources"]:
                e["sources"].append(sid)
    rows = [dict(id=i, norm=n, **e) for i, (n, e) in enumerate(sorted(qs.items()))]
    for r in rows:
        r["kinds"] = sorted({s.split(":")[0] for s in r["sources"]})
    summary = {k: len(v) for k, v in per_src.items()}
    summary["unique"] = len(rows)
    summary["cases_files_read"] = sum(1 for k, _ in srcs if k == "cases")
    summary["only_cases"] = sum(1 for r in rows if r["kinds"] == ["cases"])
    summary["only_user_questions"] = sum(1 for r in rows if r["kinds"] == ["user_questions"])
    out.write_text(json.dumps({"summary": summary, "questions": rows}, indent=1) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
