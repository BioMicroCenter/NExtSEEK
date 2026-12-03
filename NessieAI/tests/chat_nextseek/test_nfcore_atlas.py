"""load_atlas: read the curated nf-core RNA atlas and validate its integrity."""
import json
import warnings

import pytest

from chat_nextseek.seqera.nfcore_atlas import ATLAS_PATH, AtlasError, load_atlas


def _atlas(pipelines, guidance=None):
    return {
        "guidance": guidance or {"ties_are_acceptable": True, "notes": ["x"]},
        "pipelines": pipelines,
    }


def _write(tmp_path, payload):
    p = tmp_path / "atlas.json"
    p.write_text(json.dumps(payload))
    return p


def test_loads_a_minimal_valid_atlas(tmp_path):
    payload = _atlas({
        "rnaseq": {"revision": "3.28.0", "answers": "expression", "versus": {}},
    })
    out = load_atlas(_write(tmp_path, payload))
    assert out["pipelines"]["rnaseq"]["revision"] == "3.28.0"
    assert out["guidance"]["ties_are_acceptable"] is True


def test_raises_when_pipelines_key_is_missing(tmp_path):
    payload = {"guidance": {"ties_are_acceptable": True, "notes": ["x"]}}
    with pytest.raises(AtlasError, match="pipelines"):
        load_atlas(_write(tmp_path, payload))


def test_raises_when_top_level_is_not_an_object(tmp_path):
    p = tmp_path / "atlas.json"
    p.write_text(json.dumps(["not", "an", "object"]))
    with pytest.raises(AtlasError, match="pipelines"):
        load_atlas(p)


def test_raises_when_a_pipeline_entry_is_not_an_object(tmp_path):
    payload = _atlas({"rnaseq": "not an object"})
    with pytest.raises(AtlasError, match="rnaseq"):
        load_atlas(_write(tmp_path, payload))


def test_raises_when_versus_names_an_unknown_pipeline(tmp_path):
    payload = _atlas({
        "rnaseq": {"revision": "3.28.0", "answers": "expression",
                   "versus": {"nosuchthing": {"differs_by": "…"}}},
    })
    with pytest.raises(AtlasError, match="nosuchthing"):
        load_atlas(_write(tmp_path, payload))


def test_raises_when_an_entry_has_no_revision(tmp_path):
    payload = _atlas({"rnaseq": {"answers": "expression", "versus": {}}})
    with pytest.raises(AtlasError, match="revision"):
        load_atlas(_write(tmp_path, payload))


def test_warns_but_loads_when_a_versus_pair_is_one_sided(tmp_path):
    payload = _atlas({
        "rnaseq": {"revision": "3.28.0", "answers": "a",
                   "versus": {"rnasplice": {"differs_by": "…"}}},
        "rnasplice": {"revision": "2.0.0", "answers": "b", "versus": {}},
    })
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = load_atlas(_write(tmp_path, payload))
    assert out["pipelines"]["rnasplice"]["revision"] == "2.0.0"
    assert any("one-sided" in str(w.message) for w in caught)


def test_warns_when_revision_disagrees_with_the_catalog(tmp_path):
    payload = _atlas({"rnaseq": {"revision": "9.9.9", "answers": "a", "versus": {}}})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        load_atlas(_write(tmp_path, payload))
    assert any("3.28.0" in str(w.message) for w in caught)


def test_shipped_atlas_loads_clean(recwarn):
    out = load_atlas(ATLAS_PATH)
    assert set(out["pipelines"]) == {
        "rnaseq", "scrnaseq", "smrnaseq", "hlatyping", "rnafusion", "rnasplice",
        "rnavar", "riboseq", "denovotranscript", "differentialabundance", "rnadnavar",
        "stableexpression", "scdownstream", "nanoseq",
    }
    assert [str(w.message) for w in recwarn.list] == []


def test_shipped_atlas_has_ask_user_on_the_ties_that_matter():
    entry = load_atlas(ATLAS_PATH)["pipelines"]["rnaseq"]
    for neighbour in ("rnasplice", "rnafusion", "rnavar", "scrnaseq"):
        assert entry["versus"][neighbour].get("ask_user"), neighbour


# ---------------------------------------------------------------------------
# Species constraints
#
# Two migrated stories (sha-macaque-hla, sas-mouse-fusion) expect a refusal purely on species —
# HLA typing on macaques, fusion calling on mouse. Neither is answerable unless
# the atlas says so, because nothing else in the payload carries the limit: the
# sample metadata gives the organism, but only the atlas can say which
# pipelines that organism rules out.
# ---------------------------------------------------------------------------

SPECIES_LIMITED = {
    # rnafusion pins genome = 'GRCh38' in nextflow.config and its README states
    # "GRCh38 is the only supported reference" (verified at revision 4.1.3).
    "rnafusion": "HUMAN ONLY",
    # HLA is the human MHC; OptiType maps against human class I alleles.
    "hlatyping": "HUMAN ONLY",
    # Needs mirtrace_species plus mature/hairpin FASTAs — miRBase species only.
    "smrnaseq": "miRBase",
}


def test_species_limited_pipelines_declare_their_constraint():
    atlas = load_atlas()
    for key, marker in SPECIES_LIMITED.items():
        entry = atlas["pipelines"][key]
        constraint = entry.get("species_constraint")
        assert constraint, f"{key} lost its species_constraint"
        assert marker.lower() in constraint.lower(), f"{key}: {constraint!r} no longer says {marker!r}"


def test_species_constraint_is_explained_in_guidance():
    """A field the model is never told to read is a field that does nothing."""
    notes = " ".join(load_atlas()["guidance"]["notes"])
    assert "species_constraint" in notes
    assert "hard limit" in notes.lower()


def test_pipelines_without_a_species_limit_do_not_claim_one():
    """Absence must mean 'unrestricted', not 'nobody checked' — so an empty or
    placeholder value is worse than no key at all."""
    for key, entry in load_atlas()["pipelines"].items():
        if key in SPECIES_LIMITED:
            continue
        assert "species_constraint" not in entry or entry["species_constraint"], \
            f"{key} carries an empty species_constraint"


import json as _json

import chat_nextseek.seqera.nfcore_atlas as nfcore_atlas


def _file(tmp_path, name, pipelines, notes=("x",)):
    path = tmp_path / name
    path.write_text(_json.dumps({"guidance": {"notes": list(notes)}, "pipelines": pipelines}))
    return path


def test_the_default_atlas_merges_rna_and_dna():
    pipelines = load_atlas()["pipelines"]
    assert "rnaseq" in pipelines and "sarek" in pipelines


def test_a_key_in_two_files_is_refused(tmp_path, monkeypatch):
    a = _file(tmp_path, "rna.json", {"sarek": {"revision": "3.10.0", "versus": {}}})
    b = _file(tmp_path, "dna.json", {"sarek": {"revision": "3.10.0", "versus": {}}})
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS", (a, b))
    with pytest.raises(AtlasError, match="sarek"):
        load_atlas()


def test_versus_may_point_across_files_and_notes_add_up(tmp_path, monkeypatch):
    a = _file(tmp_path, "rna.json", {"rnavar": {"revision": "1.3.0", "versus": {"sarek": {"differs_by": "d"}}}},
              notes=("rna note",))
    b = _file(tmp_path, "dna.json", {"sarek": {"revision": "3.10.0", "versus": {"rnavar": {"differs_by": "d"}}}},
              notes=("dna note",))
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS", (a, b))
    atlas = load_atlas()
    assert set(atlas["pipelines"]) == {"rnavar", "sarek"}
    assert atlas["guidance"]["notes"] == ["rna note", "dna note"]


def test_a_single_path_still_reads_one_file():
    assert "sarek" not in load_atlas(ATLAS_PATH)["pipelines"]


def test_a_single_file_may_name_a_pipeline_that_lives_in_its_sibling(tmp_path):
    lone = _file(tmp_path, "lone.json", {"rnavar": {"revision": "1.3.0", "versus": {"sarek": {"differs_by": "d"}}}})
    assert "rnavar" in load_atlas(lone)["pipelines"]


def test_a_single_file_still_refuses_a_versus_key_no_file_has(tmp_path):
    lone = _file(tmp_path, "lone.json", {"rnavar": {"revision": "1.3.0", "versus": {"nosuch": {"differs_by": "d"}}}})
    with pytest.raises(AtlasError, match="nosuch"):
        load_atlas(lone)


def test_a_single_file_load_fails_loudly_on_a_malformed_sibling(tmp_path, monkeypatch):
    lone = _file(tmp_path, "lone.json", {"rnavar": {"revision": "1.3.0", "versus": {}}})
    broken = tmp_path / "broken_sibling.json"
    broken.write_text("{not json")
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS", (broken,))
    with pytest.raises(AtlasError, match="broken_sibling.json"):
        load_atlas(lone)


NEW_CHOOSABLE = ("atacseq", "chipseq", "methylseq", "cutandrun", "rnavar", "riboseq", "denovotranscript",
                 "fastquorum", "variantbenchmarking", "oncoanalyser", "createpanelrefs", "tumourevo",
                 "variantprioritization", "rnadnavar", "stableexpression", "mag", "ampliseq", "hic", "viralrecon", "nanoseq")


@pytest.mark.parametrize("key", NEW_CHOOSABLE)
def test_new_choosable_pipelines_are_in_the_merged_atlas_at_their_catalog_pin(key):
    from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
    entry = load_atlas()["pipelines"][key]
    if entry.get("launchable", True):
        assert entry["revision"] == NFCORE_PIPELINE_CATALOG[key]["default_revision"]
    else:   # choosable so the reply can say why not, never built
        assert key not in NFCORE_PIPELINE_CATALOG and entry.get("launchable_why")
    for field in ("answers", "assumes_prep", "input_you_must_have", "data_signals", "species_constraint", "versus"):
        assert entry.get(field), (key, field)


def test_bisulfite_reads_are_kept_away_from_sarek_both_ways():
    pipelines = load_atlas()["pipelines"]
    assert "sarek" in pipelines["methylseq"]["versus"]
    assert "methylseq" in pipelines["sarek"]["versus"]


@pytest.mark.parametrize("key, neighbour", [
    ("variantbenchmarking", "sarek"), ("oncoanalyser", "sarek"), ("createpanelrefs", "sarek"),
    ("tumourevo", "sarek"), ("variantprioritization", "sarek"), ("rnadnavar", "sarek"),
    ("rnadnavar", "rnavar"), ("stableexpression", "rnaseq"), ("oncoanalyser", "tumourevo"),
    ("oncoanalyser", "variantprioritization"), ("tumourevo", "variantprioritization"),
    ("createpanelrefs", "oncoanalyser"), ("mag", "ampliseq"), ("mag", "sarek"),
    ("viralrecon", "sarek"), ("viralrecon", "rnaseq"),
    ("nanoseq", "rnaseq"), ("nanoseq", "sarek"),
])
def test_the_new_pipelines_and_their_neighbours_point_at_each_other(key, neighbour):
    pipelines = load_atlas()["pipelines"]
    assert neighbour in pipelines[key]["versus"] and key in pipelines[neighbour]["versus"]


@pytest.mark.parametrize("key", ["tumourevo", "variantprioritization", "stableexpression"])
def test_pipelines_without_inputs_here_are_choosable_but_not_launchable(key):
    """Owner's ruling 2026-11-18: no NExtSEEK record can feed them yet (tumourevo and
    variantprioritization need somatic VCFs and copy-number segments, stableexpression count
    tables or public datasets), so the reply says why and builds nothing."""
    entry = load_atlas()["pipelines"][key]
    assert entry["launchable"] is False and entry["launchable_why"]


def test_viralrecon_says_its_reference_is_the_virus_and_asks_before_host_pipelines():
    """The cohort's organism names the host; a viralrecon run on the host's genome is garbage
    that finishes. The atlas says so, and both host neighbours ask which genome is meant."""
    pipelines = load_atlas()["pipelines"]
    entry = pipelines["viralrecon"]
    assert "never the host" in entry["species_constraint"]
    for neighbour in ("sarek", "rnaseq"):
        assert entry["versus"][neighbour].get("ask_user"), neighbour
        assert pipelines[neighbour]["versus"]["viralrecon"].get("ask_user"), neighbour


def test_umi_libraries_are_told_apart_from_sarek_both_ways():
    pipelines = load_atlas()["pipelines"]
    assert pipelines["fastquorum"]["versus"]["sarek"]["ask_user"]
    assert pipelines["sarek"]["versus"]["fastquorum"]["ask_user"]


def test_atac_and_chip_point_at_each_other():
    pipelines = load_atlas()["pipelines"]
    assert "chipseq" in pipelines["atacseq"]["versus"] and "atacseq" in pipelines["chipseq"]["versus"]


def test_cutandrun_points_at_chipseq_and_atacseq_both_ways():
    pipelines = load_atlas()["pipelines"]
    for other in ("chipseq", "atacseq"):
        assert pipelines["cutandrun"]["versus"][other]["ask_user"]
        assert pipelines[other]["versus"]["cutandrun"]["ask_user"]
    assert "cannot launch" not in pipelines["chipseq"]["assumes_prep"]


def test_hic_points_at_chipseq_and_atacseq_both_ways():
    """All three are genomic chromatin libraries, and the house files Hi-C contact maps as
    chromatin sequencing (A.CHRM), as it does ChIP peaks: only the library tells them apart."""
    pipelines = load_atlas()["pipelines"]
    for other in ("chipseq", "atacseq"):
        assert pipelines["hic"]["versus"][other]["ask_user"]
        assert pipelines[other]["versus"]["hic"]["ask_user"]


def test_hic_says_the_digestion_protocol_is_needed_and_paired_end_only():
    entry = load_atlas()["pipelines"]["hic"]
    assert "paired-end only" in entry["assumes_prep"]
    assert "digestion protocol" in entry["input_you_must_have"]


def test_riboseq_asks_before_taking_rna_libraries_for_footprints():
    """riboseq 2.0.0 types each row riboseq, tiseq or rnaseq (assets/schema_input.json); a cohort of
    ordinary RNA-seq alone is rnaseq, so the pair asks when the protocol does not say."""
    pipelines = load_atlas()["pipelines"]
    assert pipelines["riboseq"]["versus"]["rnaseq"]["ask_user"]
    assert "tiseq" in pipelines["riboseq"]["input_you_must_have"]


def test_riboseq_says_what_2_0_0_changed_for_a_user_comparing_with_1_x():
    """riboseq 2.0.0 CHANGELOG #160: translational efficiency counts in-frame P-sites by default,
    not comparable with 1.x's STAR + Salmon counts; #163: Ribotricer is opt-in. The atlas is what
    the selector reads, so it says both, and names deltaTE beside anota2seq (README.md)."""
    entry = load_atlas()["pipelines"]["riboseq"]
    assert entry["revision"] == "2.0.0"
    text = entry["answers"] + " " + entry["input_you_must_have"]
    assert "P-site" in text and "1.x" in text
    assert "deltaTE" in text and "anota2seq" in text
    assert "Ribotricer" in text


def test_denovotranscript_is_paired_end_only_and_points_at_rnaseq_with_a_question():
    """README.md and docs/usage.md at 1.2.1: paired-end short reads only, no reference needed."""
    entry = load_atlas()["pipelines"]["denovotranscript"]
    assert "paired-end" in entry["assumes_prep"].lower()
    assert entry["versus"]["rnaseq"]["ask_user"]


def test_differentialabundance_is_choosable_but_not_launchable():
    assert load_atlas()["pipelines"]["differentialabundance"].get("launchable") is False


def test_methylseq_and_rnaseq_point_at_each_other():
    """Spec §5.3: methylseq vs rnaseq, both directions."""
    pipelines = load_atlas()["pipelines"]
    assert pipelines["methylseq"]["versus"]["rnaseq"]["differs_by"]
    assert pipelines["rnaseq"]["versus"]["methylseq"]["differs_by"]


def test_taps_is_not_offered_until_the_template_supports_it():
    """TAPS needs methylseq's --taps with bwamem, which the launch template does not set yet
    (owner ruling pending): it must not read as a fit, and the entry says why."""
    entry = load_atlas()["pipelines"]["methylseq"]
    hints = [h.lower() for h in entry["data_signals"]["prep_kit_hints"]]
    assert "taps" not in hints
    assert "TAPS" not in entry["input_you_must_have"]
    prep = entry["assumes_prep"]
    assert "TAPS" in prep and "not offered" in prep and "--taps" in prep and "bwamem" in prep
    assert "PBAT or TAPS" not in prep


# ---------------------------------------------------------------------------
# rnavar
#
# On 2026-10-29 a dev user asked which genetic variants a lab's breast cancer
# cells express. rnavar was the answer and was never offered. Its entry was the
# thinnest in the atlas: no input or data signals, and an `answers` line in
# pipeline words ("appear in the transcripts") that a scientist's "which
# variants do these cells express" does not echo, while "express" pulls
# toward rnaseq.
# ---------------------------------------------------------------------------

def test_rnavar_carries_the_fields_the_selector_reads():
    entry = load_atlas()["pipelines"]["rnavar"]
    for field in ("answers", "assumes_prep", "input_you_must_have", "data_signals"):
        assert entry.get(field), f"rnavar has no {field}"
    assert entry["data_signals"]["library_strategy"] == ["RNA-Seq"]
    assert entry["data_signals"]["library_source"] == ["TRANSCRIPTOMIC"]


def test_rnavar_answers_in_the_words_a_scientist_uses():
    answers = load_atlas()["pipelines"]["rnavar"]["answers"].lower()
    for word in ("genetic variants", "mutations", "snps", "carry", "express"):
        assert word in answers, word


def test_a_variant_question_that_says_express_is_still_rnavar():
    pipelines = load_atlas()["pipelines"]
    assert "express" in pipelines["rnavar"]["versus"]["rnaseq"]["differs_by"]
    assert "variant question" in pipelines["rnaseq"]["versus"]["rnavar"]["differs_by"]


def test_rnavar_prep_kit_hints_name_only_library_preps():
    """Selection reads prep_kit_hints as text, so a word about the biology there ("tumour",
    "mutation") would lean any vague request on tumour RNA-seq toward rnavar."""
    hints = [h.lower() for h in load_atlas()["pipelines"]["rnavar"]["data_signals"]["prep_kit_hints"]]
    for word in ("tumour", "tumor", "cancer", "mutation"):
        assert not any(word in hint for hint in hints), word


# ---------------------------------------------------------------------------
# Pooled, sample-barcoded 3' libraries
#
# Owner's ruling, 2026-10-27: a prime-seq cohort (barcoded oligo(dT) at reverse
# transcription, 48 samples per pool) was offered rnaseq because the atlas framed
# rnaseq against scrnaseq only as "per sample or per cell": a pool of barcoded
# samples matched neither reading, and the bulk default won.
# ---------------------------------------------------------------------------

def test_rnaseq_and_scrnaseq_say_a_sample_barcoded_pool_is_scrnaseq():
    pipelines = load_atlas()["pipelines"]
    for text in (pipelines["rnaseq"]["assumes_prep"],
                 pipelines["rnaseq"]["versus"]["scrnaseq"]["differs_by"],
                 pipelines["scrnaseq"]["assumes_prep"],
                 pipelines["scrnaseq"]["versus"]["rnaseq"]["differs_by"]):
        low = text.lower()
        assert "reverse transcription" in low and "pool" in low, text
    assert "kallisto/bustools" in pipelines["rnaseq"]["versus"]["scrnaseq"]["differs_by"]
    assert "never rnaseq" in pipelines["scrnaseq"]["versus"]["rnaseq"]["differs_by"]


def test_a_one_sample_per_library_3prime_tag_library_stays_rnaseq():
    differs = load_atlas()["pipelines"]["rnaseq"]["versus"]["scrnaseq"]["differs_by"]
    assert "one sample per library" in differs and "stays rnaseq" in differs


# ---------------------------------------------------------------------------
# Microbial communities: amplicon (ampliseq 2.10.0) against shotgun (mag 5.5.0)
#
# Both read the DNA of a community and both answer "which microbes are here", so the
# library prep is the only thing that tells them apart: PCR of one marker gene, or all
# the DNA fragmented at random. The pair asks when the protocol does not say.
# ---------------------------------------------------------------------------

def test_amplicon_and_shotgun_metagenomes_ask_which_prep_both_ways():
    pipelines = load_atlas()["pipelines"]
    for key, other in (("mag", "ampliseq"), ("ampliseq", "mag")):
        pair = pipelines[key]["versus"][other]
        assert pair["ask_user"] and "16S" in pair["ask_user"] and "shotgun" in pair["ask_user"]


def test_ampliseq_names_the_primers_and_the_marker_gene_it_needs():
    """FW_primer and RV_primer abort the run unless skip_cutadapt (the template's required_user_params);
    the marker gene sets dada_ref_taxonomy (nextflow_schema.json 2.10.0, docs/usage.md)."""
    entry = load_atlas()["pipelines"]["ampliseq"]
    need = entry["input_you_must_have"]
    assert "primer" in need and "skip_cutadapt" in need and "dada_ref_taxonomy" in need
    assert "AMPLICON" in entry["data_signals"]["library_strategy"]


def test_mag_says_bin_qc_and_bin_taxonomy_are_off_and_names_the_platform_column():
    """The template keeps skip_binqc and skip_gtdbtk on (no database hosted); mag 5.5.0's
    assets/schema_input.json makes short_reads_1 depend on short_reads_platform."""
    entry = load_atlas()["pipelines"]["mag"]
    assert "GTDB-Tk" in entry["answers"] and "off" in entry["answers"]
    assert "ILLUMINA" in entry["input_you_must_have"]
    assert "METAGENOMIC" in entry["data_signals"]["library_source"]


def test_a_host_wgs_library_stays_with_sarek_and_a_metagenome_with_mag():
    pipelines = load_atlas()["pipelines"]
    assert pipelines["mag"]["versus"]["sarek"]["ask_user"]
    assert "never sarek" in pipelines["sarek"]["versus"]["mag"]["differs_by"]


def test_nanoseq_is_told_apart_by_the_platform_with_a_question_both_ways():
    """Nanopore and Illumina reads of one molecule feed different pipelines: the versus entries say
    the platform decides and ask for it."""
    pipelines = load_atlas()["pipelines"]
    for a, b in (("nanoseq", "rnaseq"), ("rnaseq", "nanoseq"), ("nanoseq", "sarek"), ("sarek", "nanoseq")):
        entry = pipelines[a]["versus"][b]
        assert "Nanopore" in entry["differs_by"] and "Nanopore" in entry["ask_user"], (a, b)
    assert "HUMAN ONLY" in pipelines["nanoseq"]["species_constraint"]


# --- the third atlas file: pipelines that are neither host RNA nor host DNA ------------------

def test_the_other_atlas_is_one_of_the_merged_files():
    assert nfcore_atlas.OTHER_ATLAS_PATH in nfcore_atlas.ATLAS_PATHS
    assert nfcore_atlas.OTHER_ATLAS_PATH.name == "nfcore_other_atlas.json"
    assert len(set(nfcore_atlas.ATLAS_PATHS)) == len(nfcore_atlas.ATLAS_PATHS)


def test_the_other_atlas_guidance_says_what_it_holds_and_reaches_the_merged_guidance():
    other = _json.loads(nfcore_atlas.OTHER_ATLAS_PATH.read_text())
    notes = " ".join(other["guidance"]["notes"])
    for word in ("metagenom", "assembl", "protein", "raw reads"):
        assert word in notes, word
    assert set(other["guidance"]["notes"]) <= set(load_atlas()["guidance"]["notes"])


def test_a_file_allowed_to_be_empty_loads_and_adds_nothing(tmp_path, monkeypatch):
    rna = _file(tmp_path, "rna.json", {"rnaseq": {"revision": "3.28.0", "versus": {}}})
    other = _file(tmp_path, "other.json", {}, notes=("other note",))
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS", (rna, other))
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS_ALLOWED_EMPTY", frozenset({other}))
    atlas = load_atlas()
    assert set(atlas["pipelines"]) == {"rnaseq"}
    assert "other note" in atlas["guidance"]["notes"]
    assert load_atlas(other)["pipelines"] == {}


def test_any_other_file_with_no_pipelines_is_still_refused(tmp_path, monkeypatch):
    rna = _file(tmp_path, "rna.json", {})
    other = _file(tmp_path, "other.json", {})
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS", (rna, other))
    monkeypatch.setattr(nfcore_atlas, "ATLAS_PATHS_ALLOWED_EMPTY", frozenset({other}))
    with pytest.raises(AtlasError, match="non-empty"):
        load_atlas()
    with pytest.raises(AtlasError, match="non-empty"):
        load_atlas(rna)


def test_every_atlas_file_is_a_pipeline_scenarios_fingerprint_input():
    """A recorded selection is valid only for the atlases it saw, so each file the merge
    reads must be hashed."""
    from NessieAI.tests.pipeline_scenarios.fingerprint import INPUTS
    for path in nfcore_atlas.ATLAS_PATHS:
        assert any(i.endswith("seqera/" + path.name) for i in INPUTS), path.name
