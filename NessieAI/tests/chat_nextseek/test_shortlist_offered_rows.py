"""Which catalog rows a question may choose from (entity review, 2026-12-23).

The embedding ranking holds only rows on offer: a row the box does not serve takes no place in it.

Every row here is invented.
"""
from __future__ import annotations

import numpy as np

from chat_nextseek.helpers.tools.catalog_match import shortlist_catalog
from chat_nextseek.helpers.tools.catalog_semantic import SemanticIndex, doc_assay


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
