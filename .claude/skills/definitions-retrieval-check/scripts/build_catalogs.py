#!/usr/bin/env python3
"""Nessie's catalog files for one set of definitions, through the app's own export mappers.

usage: build_catalogs.py <definitions.json> <out dir> --served <titles.json | dump.json> [--ids <export.json>]
                         [--add-served "Title" ...]

<definitions.json>  a Definitions export (GET /nextseek_api/definitions/export/: sample_types, assays) or a
                    definitions_from_prod dump (tables["dmac.sample_types_context"], tables["dmac.assay_context"]).
--served            the box's dmac.internal_assays titles: a JSON list of strings, or a dump whose
                    tables["dmac.internal_assays"] holds them. Use the SAME list for old and new.
--add-served        a title the change itself adds to internal_assays (e.g. a new internal assay).
--ids               an export whose sampletype_id fills rows that lack one (dumps carry no id column).

The four mappers (map_sampletype, map_sampletype_min, map_assay, map_assay_min) are read from
NessieAI/chat_nextseek/src/chat_nextseek/config.py at run time, so a mapper change is picked up, never copied.
Writes sampletypes_db.json, min_sampletypes_db.json, assays_db.json, min_assays_db.json, served_titles.json.
"""
import argparse, ast, json, textwrap
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[4] / "NessieAI/chat_nextseek/src/chat_nextseek/config.py"
MAPPERS = ("map_sampletype", "map_sampletype_min", "map_assay", "map_assay_min")


def load_mappers(config=CONFIG):
    src = config.read_text()
    ns = {}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name in MAPPERS and node.name not in ns:
            exec(textwrap.dedent(ast.get_source_segment(src, node)), ns)
    missing = [m for m in MAPPERS if m not in ns]
    if missing:
        raise SystemExit(f"mappers not found in {config}: {missing}")
    return ns


def rows_of(doc):
    if "sample_types" in doc:
        return doc["sample_types"], doc["assays"]
    t = doc["tables"]
    return t["dmac.sample_types_context"], t["dmac.assay_context"]


def served_titles(path):
    d = json.loads(Path(path).read_text())
    if isinstance(d, dict):
        d = [r["internal_assay_title"] for r in d["tables"]["dmac.internal_assays"]]
    return [t[1] if isinstance(t, list) else t for t in d]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("definitions"); ap.add_argument("out")
    ap.add_argument("--served", required=True); ap.add_argument("--ids"); ap.add_argument("--add-served", nargs="*", default=[])
    a = ap.parse_args()
    m = load_mappers()
    ids = {r["sample_type"]: r.get("sampletype_id") for r in json.load(open(a.ids))["sample_types"]} if a.ids else {}
    st_rows, as_rows = rows_of(json.load(open(a.definitions)))
    st_rows = [dict(r, sampletype_id=r.get("sampletype_id") or ids.get(r.get("sample_type"))) for r in st_rows]
    full_st = [m["map_sampletype"](r) for r in st_rows]
    full_as = [m["map_assay"](r) for r in as_rows]
    served = list(dict.fromkeys(served_titles(a.served) + a.add_served))
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("sampletypes_db.json", full_st), ("min_sampletypes_db.json", [m["map_sampletype_min"](r) for r in full_st]),
                       ("assays_db.json", full_as), ("min_assays_db.json", [m["map_assay_min"](r) for r in full_as]),
                       ("served_titles.json", sorted(served, key=str.casefold))):
        (out / name).write_text(json.dumps(rows, indent=2))
    have = {r["Name"].casefold() for r in full_as}
    sv = {t.casefold() for t in served}
    print(json.dumps({"out": str(out), "sample_types": len(full_st), "assay_rows": len(full_as), "served_titles": len(served),
                      "served_without_definition": sorted(t for t in served if t.casefold() not in have),
                      "defined_not_served": sum(1 for r in full_as if r["Name"].casefold() not in sv),
                      "retired_rows": sum(1 for r in full_st + full_as if "(retired)" in (r.get("Name") or "")
                                          or (r.get("Description") or "").startswith("Retired"))}, indent=1))


if __name__ == "__main__":
    main()
