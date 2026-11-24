#!/usr/bin/env python3
"""Recorded Nessie turns: question, shortlist and entity agent output, from pulled run folders.

usage: extract_recorded.py <out.json> <run folder or CI-reports dir> ...
A run folder holds turns.json (q, id) and tasks/<id>.json (result.debug). Instance is read from
the folder path (prod-* / dev-*). Turns with no shortlist_diagnostics are kept with shortlist None.
"""
import json, re, sys
from pathlib import Path


def debug_of(task):
    r = task.get("result")
    if isinstance(r, str):
        try:
            r = json.loads(r)
        except Exception:
            return None
    return (r or {}).get("debug") if isinstance(r, dict) else None


def main():
    out, roots = Path(sys.argv[1]), [Path(a) for a in sys.argv[2:]]
    rows = []
    for root in roots:
        for tj in sorted(root.rglob("turns.json")):
            run = tj.parent
            m = re.search(r"(prod|dev)[-_]", str(run.relative_to(root.parent)))
            inst = m.group(1) if m else "unknown"
            try:
                turns = json.loads(tj.read_text())
            except Exception:
                continue
            if not isinstance(turns, list):
                continue
            for t in turns:
                if not isinstance(t, dict) or "id" not in t:
                    continue
                f = run / "tasks" / f"{t['id']}.json"
                if not f.exists():
                    continue
                try:
                    dbg = debug_of(json.loads(f.read_text()))
                except Exception:
                    continue
                if not isinstance(dbg, dict) or not isinstance(dbg.get("entity_result"), dict):
                    continue
                er, sd = dbg["entity_result"], dbg.get("shortlist_diagnostics")
                ent = ((dbg.get("cost") or {}).get("by_agent") or {}).get("entity") or {}
                rows.append({
                    "run": str(run.relative_to(root.parent)), "instance": inst, "task": t["id"],
                    "q": t.get("q"), "case": t.get("case") or t.get("case_id"),
                    "entity_st": er.get("sampletypes") or [], "entity_assays": er.get("assays") or [],
                    "entity_projects": er.get("projects") or [], "entity_keywords": er.get("keywords") or [],
                    "entity_cost": ent,
                    "shortlist": None if not isinstance(sd, dict) else {
                        "enabled": sd.get("enabled"), "fallback": sd.get("fallback_reason"),
                        "st": sd.get("sampletype_codes"), "assays": sd.get("assay_codes"),
                        "st_ranks": sd.get("sampletype_ranks"), "assay_ranks": sd.get("assay_ranks")},
                })
    out.write_text(json.dumps(rows, indent=1) + "\n")
    import collections
    c = collections.Counter((r["instance"], r["shortlist"] is not None and bool(r["shortlist"].get("enabled"))) for r in rows)
    print(len(rows), "turns;", dict(c))


if __name__ == "__main__":
    main()
