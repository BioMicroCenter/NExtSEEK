"""Which catalog rows a question may choose from (entity review, 2026-12-23).

1. The embedding ranking holds only rows on offer: a row the box does not serve takes no place in it.
2. A retired definition ("Retired: use X.") is on offer only to a question that names it.

Every row here is invented, except where a test reads the committed catalog on purpose.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

import chat_nextseek
from chat_nextseek.helpers.tools import catalog_match as cm
from chat_nextseek.helpers.tools.catalog_match import shortlist_catalog
from chat_nextseek.helpers.tools.catalog_semantic import SemanticIndex, doc_assay

CONTEXT = Path(chat_nextseek.__file__).parent / "context"


def by_order(*names):
    """An encoder that ranks the rows whose text starts with ``names`` in that order; the question points at rank 1."""
    def encode(texts):
        out = np.zeros((len(texts), 2), dtype=np.float32)
        for i, t in enumerate(texts):
            rank = next((k for k, n in enumerate(names) if t.startswith(n)), 0)
            angle = rank * (np.pi / 2) / (len(names) + 1)
            out[i] = (np.cos(angle), np.sin(angle))
        return out
    return encode


def index(rows, key, order, tmp_path, doc=doc_assay):
    return SemanticIndex(rows, f"idx_{key}", doc, lambda r: r[key], tmp_path, encoder=by_order(*order))


def assay(name, description="", tags=""):
    return {"Name": name, "Description": description, "Tags": tags}


def stype(code, name="", description="", tags=""):
    return {"SampleType": code, "Name": name, "Description": description, "Tags": tags}


def assays_for(question, served, full, order, tmp_path, **cut):
    _, got, diag = shortlist_catalog(question, [], served, assay_index=index(full, "Name", order, tmp_path), **cut)
    assert diag["enabled"] is True, diag["fallback_reason"]
    return [r["Name"] for r in got], diag


# ---- 1. the embedding ranking holds only rows on offer ----

def test_rows_the_box_does_not_serve_take_no_place_in_the_embedding_ranking(tmp_path):
    unserved = [f"Unserved {i}" for i in range(8)]
    served = [assay("Quenching"), assay("Annealing"), assay("Etching")]
    full = [assay(n) for n in unserved] + served
    order = unserved + ["Annealing", "Quenching", "Etching"]
    names, diag = assays_for("zzz", served, full, order, tmp_path, min_k=3, max_k=3)
    assert set(names) == {"Annealing", "Quenching", "Etching"}
    assert {n: r["sem"] for n, r in diag["assay_ranks"].items()} == {"Annealing": 1, "Quenching": 2, "Etching": 3}


def test_a_served_title_in_other_case_keeps_its_embedding_rank(tmp_path):
    """The box's spelling and the definition's may differ in case (assay_catalog joins them ignoring case)."""
    served = [assay("Cold challenge"), assay("Etching")]
    full = [assay("Cold Challenge"), assay("Etching")]
    names, diag = assays_for("zzz", served, full, ["Cold Challenge", "Etching"], tmp_path)
    assert diag["assay_ranks"]["Cold challenge"]["sem"] == 1
    assert set(names) == {"Cold challenge", "Etching"}


# ---- 2. retired definitions ----

RETIRED = "Retired: use Annealing. Slow cooling is annealing; the old title keeps its samples."


@pytest.mark.parametrize("indexed", [True, False], ids=["embedding", "words only"])
def test_a_retired_row_is_not_offered_unless_the_question_names_it(tmp_path, indexed):
    rows = [assay("Slow Cooling (SC)", RETIRED, "slow cooling, retired"), assay("Annealing", "Slow cooling of glass.")]
    idx = index(rows, "Name", ["Slow Cooling", "Annealing"], tmp_path) if indexed else None

    def names(q):
        return [r["Name"] for r in shortlist_catalog(q, [], rows, assay_index=idx)[1]]

    assert names("Which samples were cooled slowly?") == ["Annealing"]
    assert set(names("Which samples went through slow cooling?")) == {"Slow Cooling (SC)", "Annealing"}
    assert set(names("samples from Slow Cooling (SC)")) == {"Slow Cooling (SC)", "Annealing"}


@pytest.mark.parametrize("question, offered", [
    ("Show me the analysis files", False),        # "anaLYSis" holds the code's letters
    ("Do we have LYS samples?", True),
    ("where did LYS-210101ABC-3 come from", True),
    ("any D.LYS files", False),                   # another code that ends in these letters
    ("lysed cells", False),
])
def test_a_retired_sample_type_is_named_by_its_code_as_a_word(question, offered):
    rows = [stype("LYS", "Cell Lysate", "Retired: use CEX. A lysate is a cell extract.", "LYS, retired"),
            stype("CEX", "Cell Extract", "Cell-free material made from cells.", "cell extract, cell lysate")]
    st, _, _ = shortlist_catalog(question, rows, [])
    assert ("LYS" in [r["SampleType"] for r in st]) is offered
    assert "CEX" in [r["SampleType"] for r in st]


@pytest.mark.parametrize("description, retired", [
    ("Retired: use CEX.", True), ("  retired. Use CEX.", True), ("", False), (None, False),
    ("Holds samples. It replaces the retired type LYS.", False), ("Retirement study visits.", False),
])
def test_only_a_description_that_opens_with_retired_marks_a_row(description, retired):
    assert cm.is_retired({"Description": description}) is retired


def test_the_committed_catalog_marks_every_retired_row_the_same_way():
    """The rule reads the description. The curators also tag these rows "retired": the two must agree."""
    for name in ("min_sampletypes_db.json", "min_assays_db.json"):
        rows = json.loads((CONTEXT / name).read_text(encoding="utf-8"))
        tagged = {r.get("SampleType") or r["Name"] for r in rows
                  if "retired" in [t.strip().lower() for t in (r.get("Tags") or "").split(",")]}
        assert tagged, f"no retired rows in {name}: this test no longer checks anything"
        assert {r.get("SampleType") or r["Name"] for r in rows if cm.is_retired(r)} == tagged
