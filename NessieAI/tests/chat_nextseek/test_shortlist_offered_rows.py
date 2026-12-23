"""Which catalog rows a question may choose from, and what counts in the word match (entity review, 2026-12-23).

1. The embedding ranking holds only rows on offer: a row the box does not serve takes no place in it.
2. A retired definition ("Retired: use X.") gives way to X: it is on offer only to a question that names it, or when
   X is not on the list.
3. Filler words ("that", "with", "show me") score nothing, in the question or in a definition.
4. The rows closest in meaning always stay, and a word ranking in which nothing matched has no vote.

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
from chat_nextseek.helpers.tools.catalog_semantic import SemanticIndex, doc_assay, doc_sampletype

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


@pytest.mark.parametrize("indexed", [True, False], ids=["embedding", "words only"])
def test_a_retired_row_stays_when_the_row_it_points_to_is_not_on_the_list(tmp_path, indexed):
    """A box can serve the old title alone: hiding it would leave that assay with no row at all."""
    old = assay("Slow Cooling", RETIRED, "slow cooling, retired")
    rows = [old, assay("Etching", "Acid on glass.")]
    idx = index(rows, "Name", ["Slow Cooling", "Etching"], tmp_path) if indexed else None

    def names(served):
        return {r["Name"] for r in shortlist_catalog("Which samples were cooled slowly?", [], served, assay_index=idx)[1]}

    assert "Slow Cooling" in names(rows)
    assert "Slow Cooling" in names(rows + [assay("Anneal", "Another assay: its title only starts the replacement's.")])
    assert "Slow Cooling" in names([old, assay("Annealing", "Retired: use Tempering. Nobody serves that either.")])
    assert "Slow Cooling" not in names(rows + [assay("annealing", "Slow cooling of glass, spelled the box's way.")])


@pytest.mark.parametrize("text, live, hidden", [
    ("Retired: use Casting Analysis. One analysis covers all.", "Casting", False),     # a longer title's first word
    ("Retired: use Casting Analysis. One analysis covers all.", "Casting Analysis", True),
    ("Retired: use Casting", "Casting", True),
    ("Retired: use Casting (Sand). Same furnace.", "Casting (Sand)", True),
    ("Retired: use Casting (Sand). Same furnace.", "Casting", False),
    ("Retired: use Casting or Etching (either holds it).", "Casting", True),
    ("Retired: use D.IMG. Images are images.", "D", False),
    ("Retired: use D.IMG. Images are images.", "D.IMG", True),
])
def test_the_replacement_is_the_whole_title_the_text_gives(text, live, hidden):
    got = shortlist_catalog("zzz", [], [assay("Pouring", text), assay(live, "Live.")])[1]
    assert ("Pouring" not in [r["Name"] for r in got]) is hidden


@pytest.mark.parametrize("description, retired", [
    ("Retired: use CEX.", True), ("  retired: Use CEX.", True), ("", False), (None, False),
    ("Holds samples. It replaces the retired type LYS.", False), ("Retirement study visits.", False),
    ("Retired breeder mice kept for ageing studies.", False), ("Retired: nobody knows what this was.", False),
])
def test_only_a_description_that_opens_with_retired_use_marks_a_row(description, retired):
    assert cm.is_retired({"Description": description}) is retired


def test_the_committed_catalog_marks_every_retired_row_the_same_way():
    """The rule reads the description. The curators also tag these rows "retired": the two must agree."""
    for name in ("min_sampletypes_db.json", "min_assays_db.json"):
        rows = json.loads((CONTEXT / name).read_text(encoding="utf-8"))
        tagged = {r.get("SampleType") or r["Name"] for r in rows
                  if "retired" in [t.strip().lower() for t in (r.get("Tags") or "").split(",")]}
        assert tagged, f"no retired rows in {name}: this test no longer checks anything"
        assert {r.get("SampleType") or r["Name"] for r in rows if cm.is_retired(r)} == tagged


# ---- 3. filler words ----

def scores(question, rows):
    return {r["SampleType"]: s for _, s, r in cm.lexical_scores(question, rows, cm._doc_from_sampletype, "SampleType")}


def test_filler_words_in_a_definition_do_not_move_its_score():
    plain = stype("GLS", "Glass", "Clear brittle solid used in windows", "glass")
    wordy = dict(plain, SampleType="GLT", Description="This is the clear and brittle solid that is used in windows with")
    plain = dict(plain, SampleType="GLT")
    q = "Show me all the glass that we have with windows"
    assert scores(q, [plain]) == scores(q, [wordy])


def test_filler_words_in_the_question_do_not_move_a_score():
    rows = [stype("GLS", "Glass", "Clear brittle solid", "glass"), stype("SND", "Sand", "Loose grains", "sand")]
    assert scores("glass sand", rows) == scores("Can you show me which of our glass is with the sand?", rows)


@pytest.mark.parametrize("question, code", [
    ("Find me the owls that we have with wing and song data", "OWL"),
    ("Which of our ferns do we have wing and song samples for?", "FRN"),
])
def test_wordy_definitions_do_not_crowd_out_the_type_the_question_names(question, code):
    """The November case: the right type's terse new text lost its "that" and "with", and dozens of rows that only
    shared such words with the question outranked it."""
    rows = [stype("OWL", "Owl", "Night bird.", "owl, owls"), stype("FRN", "Fern", "Shade plant.", "fern, ferns")]
    rows += [stype(f"X{i}", f"Thing {i}", "One of the things that we have, which you find with our data for me.",
                   f"thing {i}") for i in range(30)]
    ranked = sorted(cm.lexical_scores(question, rows, cm._doc_from_sampletype, "SampleType"), key=lambda x: -x[1])
    assert ranked[0][2]["SampleType"] == code


def test_a_question_of_filler_words_alone_still_ranks():
    st, _, _ = shortlist_catalog("show me all of them", [stype("GLS", "Glass"), stype("SND", "Sand")], [])
    assert len(st) == 2


def test_no_filler_word_is_a_sample_type_code():
    rows = json.loads((CONTEXT / "min_sampletypes_db.json").read_text(encoding="utf-8"))
    codes = {c for r in rows for c in (r["SampleType"].lower(), r["SampleType"].lower().split(".")[-1])}
    assert not codes & cm.FILLER_WORDS


def test_doc_sampletype_is_unchanged_by_the_filler_rule():
    """Only the word match drops filler words: the embedded text keeps whole sentences."""
    assert "that is" in doc_sampletype(stype("GLS", "Glass", "A solid that is clear"))


def test_the_words_every_question_uses_here_are_filler_too():
    rows = [stype("GLS", "Glass", "Clear solid.", "glass"),
            stype("D.GLS", "Glass Data", "Data files of samples, one sample per data file.", "sample data, dataset")]
    assert scores("glass", rows) == scores("glass sample data and datasets", rows)


def test_filler_words_leave_both_sides_of_the_text_comparison():
    """The question's words partly miss the row, so the row's own length counts in the comparison."""
    row = stype("GLS", "Glass", "Brittle pane", "glass")
    wordy = dict(row, Description="Brittle and this is what we have with the pane of it")
    q = "glass quartz feldspar basalt"
    assert scores(q, [row]) == scores(q, [wordy])


def test_a_question_of_filler_words_alone_keeps_its_words():
    assert cm._content("Show me all of them") == "show me all of them"


def test_a_code_is_looked_for_in_the_whole_question():
    """ "a" is filler, but it is also the first half of a code typed with a space."""
    rows = [stype("A.GEX", "Gene Expression"), stype("GLS", "Glass")]
    assert [hit for hit, _, _ in cm.lexical_scores("a gex", rows, cm._doc_from_sampletype, "SampleType")] == [True, False]


# ---- 4. the two rankings together ----

def test_the_rows_closest_in_meaning_always_stay(tmp_path):
    """Thirty rows share the question's odd words, and none of the three closest in meaning does."""
    near = ["Near 1", "Near 2", "Near 3"]
    rows = [assay(f"Wordy {i}", "zigzag quux") for i in range(30)] + [assay(n) for n in near]
    order = near + [f"Wordy {i} " for i in range(30)]
    names, _ = assays_for("zigzag quux", rows, rows, order, tmp_path, min_k=5, max_k=20)
    assert set(near) <= set(names)


def test_a_word_ranking_in_which_nothing_matched_has_no_vote(tmp_path):
    rows = [assay(f"Assay {i}") for i in range(20)]
    order = [f"Assay {i} " for i in reversed(range(20))]
    for r in rows:
        r["Tags"] = "x"                        # so each text starts with its own name and a space
    _, diag = assays_for("zzz", rows, rows, order, tmp_path, min_k=5, max_k=20)
    assert {n: (r["lex"], r["fused"]) for n, r in diag["assay_ranks"].items() if r["sem"] == 1} == {"Assay 19": (None, 1)}
    assert all(r["lex"] is None for r in diag["assay_ranks"].values())


def test_the_word_ranking_still_answers_when_the_question_cannot_be_embedded(tmp_path):
    rows = [assay("Assay A"), assay("Assay B")]
    idx = index(rows, "Name", ["Assay A", "Assay B"], tmp_path)
    idx.query = lambda text, top_n: []         # what SemanticIndex.query answers when the encoder fails
    assert len(shortlist_catalog("zzz", [], rows, assay_index=idx)[1]) == 2
