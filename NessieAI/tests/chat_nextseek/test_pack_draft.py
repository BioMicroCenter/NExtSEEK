"""The pack drafter, on sarek 3.12.0's committed schemas and default nf-test snapshot."""
import json
from pathlib import Path

import pytest

from chat_nextseek.seqera.nfcore_schema import clear_cache
from chat_nextseek.seqera.pack_draft import draft, draft_map_skeleton, list_snapshots, snapshot_paths

FIX = Path(__file__).parent / "fixtures" / "nfcore"


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_cache()
    yield
    clear_cache()


def _fetch(url: str) -> bytes:
    if url.startswith("https://api.github.com/"):
        return json.dumps({"tree": [{"path": "tests/default.nf.test.snap"},
                                    {"path": "tests/default.nf.test"}]}).encode()
    if url.endswith("/tests/default.nf.test.snap"):
        return (FIX / "sarek.default.nf.test.snap").read_bytes()
    return (FIX / f"sarek.{url.rsplit('/', 1)[-1]}").read_bytes()


@pytest.fixture
def drafted():
    return draft("sarek", "3.12.0", _fetch)


def test_catalog_row_comes_from_the_pinned_schemas(drafted):
    row = drafted["catalog_row"]
    assert row["default_revision"] == "3.12.0"
    assert row["reference_cli_flags"] == ["genome", "fasta"]
    assert row["required_columns"] == ["patient", "sample"]
    assert row["samplesheet_input_kind"] == "fastq"


def test_traps_flag_patterns_that_reject_gzip_and_remote_defaults(drafted):
    traps = drafted["traps"]
    # 3.12.0 dropped --intervals' .bed/.interval_list pattern (it also takes false); ascat's
    # .zip pattern is still a gzip trap.
    assert any(t.startswith("--ascat_alleles: pattern") and "gzipped" in t for t in traps), traps
    assert not any(t.startswith("--fasta:") for t in traps), traps
    assert any(t.startswith("--vep_cache: defaults to s3://") for t in traps), traps


def test_menu_skips_reference_and_hidden_params(drafted):
    menu = drafted["params_menu"]
    assert menu["tools"]["type"] == "string"
    assert "genome" not in menu and "fasta" not in menu
    assert all(not name.startswith("igenomes_") for name in menu)


def test_menu_reads_a_list_type_as_its_first_known_type():
    from chat_nextseek.seqera.pack_draft import draft_params_menu
    schema = {"$defs": {"consensus": {"properties": {
        "call_min_reads": {"type": ["integer", "string"], "default": "1 1 1"},
        "odd": {"type": ["null", "nonsense"]}}}}}
    menu = draft_params_menu(schema)
    assert menu["call_min_reads"]["type"] == "int"
    assert menu["odd"]["type"] == "string"


def test_schema_defaults_pass_their_own_schema(drafted):
    assert drafted["default_check_skipped"] is None
    assert drafted["default_check_errors"] == []


def test_snapshot_paths_are_files_not_folders():
    snap = json.loads((FIX / "sarek.default.nf.test.snap").read_text())
    paths = snapshot_paths(snap)
    assert "variant_calling/strelka/test/test.strelka.variants.vcf.gz" in paths
    assert "preprocessing/recalibrated/test/test.recal.cram" in paths
    assert "csv" not in paths and "variant_calling" not in paths


def _sarek_snap() -> dict:
    return json.loads((FIX / "sarek.default.nf.test.snap").read_text())


def test_snapshot_paths_hold_only_files_a_run_writes():
    paths = snapshot_paths(_sarek_snap())
    assert paths
    assert not any("WARN" in p for p in paths), [p for p in paths if "WARN" in p]
    assert not any(any(c.isspace() for c in p) or ":" in p for p in paths)
    assert not any(p.startswith("/") for p in paths)
    assert "reference" not in paths


def test_snapshot_paths_skip_the_stub_run_by_default():
    snap = _sarek_snap()
    paths = snapshot_paths(snap)
    assert "multiqc/multiqc_data/.stub" not in paths
    assert "preprocessing/markduplicates/test/test.cram" not in paths
    assert "preprocessing/recalibrated/test/test.recal.cram" in paths
    stub_key = next(k for k in snap if "-stub" in k)
    stub = snapshot_paths(snap, test_name=stub_key)
    assert "multiqc/multiqc_data/.stub" in stub
    assert "preprocessing/markduplicates/test/test.cram" in stub


@pytest.mark.parametrize("revision", ["dev", "master", "3.x.0"])
def test_map_skeleton_rejects_a_revision_without_a_numeric_minor(revision):
    with pytest.raises(ValueError, match="numeric"):
        draft_map_skeleton("sarek", revision, [])


def test_map_skeleton_accepts_a_dev_suffix_on_the_patch():
    assert draft_map_skeleton("sarek", "3.10.0dev", [])["applies_to_versions"] == ">=3.10,<3.11"


def test_map_skeleton_pins_the_minor_release(drafted):
    skel = drafted["map_skeleton"]
    assert skel["applies_to_versions"] == ">=3.12,<3.13"
    assert "variant_calling" in skel["_files_by_folder"]


def test_a_truncated_tree_is_an_error_not_a_short_snapshot_list():
    def truncated(url):
        return json.dumps({"truncated": True, "tree": [{"path": "tests/default.nf.test.snap"}]}).encode()

    with pytest.raises(ValueError, match="truncated"):
        list_snapshots("sarek", "3.12.0", truncated)
    assert list_snapshots("sarek", "3.12.0", _fetch) == ["tests/default.nf.test.snap"]


@pytest.mark.parametrize("properties, kind", [
    ({"sample": {}, "fastq_1": {}}, "fastq"),
    ({"sample": {}, "cram": {}}, "bam"),
    ({"sample": {}, "fasta": {"pattern": r"^\S+\.(fasta|fas|fna|fa)(\.gz)?$"}}, "fasta"),
    ({"id": {}, "fasta": {"pattern": r"^\S+\.(fa(sta)?|faa|yaml|yml|json)$"}}, "protein_fasta"),
    ({"sample": {}, "filtered": {"pattern": r"^\S+\.(h5ad|h5|rds|RDS|csv)$"}}, "matrix"),
    ({"group_id": {}, "filepath": {}}, "other"),
])
def test_the_drafted_input_kind_is_a_registered_kind_or_other(properties, kind):
    from chat_nextseek.seqera.input_kinds import INPUT_KINDS
    from chat_nextseek.seqera.pack_draft import draft_catalog_row
    row = draft_catalog_row("toy", "1.0.0", {}, {"items": {"properties": properties}})
    assert row["samplesheet_input_kind"] == kind
    assert kind == "other" or kind in INPUT_KINDS
