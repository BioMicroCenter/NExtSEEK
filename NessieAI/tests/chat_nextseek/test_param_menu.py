"""The parameter menus (seqera/param_menus/): complete against the pinned nf-core schema, and in
step with the curated template the launch reads its defaults from."""
import json

import pytest

from NessieAI.paths import CHAT_NEXTSEEK_DIR
from chat_nextseek.seqera import param_menu as pm
from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
from chat_nextseek.seqera.pipeline_params import agent_param_names, build_run_params, load_pipeline_context

FIXTURES = CHAT_NEXTSEEK_DIR.parent / "tests" / "chat_nextseek" / "fixtures" / "nfcore"


def _schema_properties(key: str) -> dict:
    schema = json.loads((FIXTURES / f"{key}.nextflow_schema.json").read_text())
    groups = schema.get("$defs") or schema.get("definitions") or {}
    return {name: spec for group in groups.values() for name, spec in (group.get("properties") or {}).items()}


def _upstream_default(spec: dict):
    default = spec.get("default")
    return False if default is None and spec.get("type") == "boolean" else default


MENUS = pm.menu_pipelines()


# Made launchable on dev (PR 179) after the menus were written: until each gets a menu it keeps
# the curated template menu and its rules in nfcore_param_atlas.json. Take a key out of here
# when its menu lands.
NO_MENU_YET = {"ampliseq", "eager", "funcscan", "hic", "mag", "pangenome", "proteinfold",
               "raredisease", "scdownstream", "taxprofiler", "viralrecon"}


def test_menus_cover_the_launchable_atlas_pipelines():
    """Every pipeline the selection atlas can choose and Nessie can launch has a menu, except
    the ones listed as still waiting for one."""
    from chat_nextseek.seqera.nfcore_atlas import load_atlas
    launchable = set(load_atlas()["pipelines"]) & set(NFCORE_PIPELINE_CATALOG)
    assert launchable - set(MENUS) == NO_MENU_YET
    assert pm.has_menu("rnaseq") and not pm.has_menu("ampliseq")


@pytest.mark.parametrize("key", MENUS)
def test_a_menu_is_for_the_revision_that_runs(key):
    assert pm.load_menu(key)["revision"] == NFCORE_PIPELINE_CATALOG[key]["default_revision"]


@pytest.mark.parametrize("key", MENUS)
def test_the_menu_and_its_exclusions_account_for_every_schema_parameter(key):
    """A parameter nf-core adds on a version bump must be put in the menu or excluded with a reason."""
    menu = pm.load_menu(key)
    listed = set(menu["params"]) | {p for names in menu["excluded"].values() for p in names}
    schema = set(_schema_properties(key))
    assert schema - listed == set(), "add these to the menu or to excluded"
    assert listed - schema == set(), "not parameters of this revision"


@pytest.mark.parametrize("key", MENUS)
def test_each_default_is_what_the_launch_runs_with(key):
    """The template's default where it sets one (it is merged into params.yml), else upstream's."""
    template = load_pipeline_context(key)["params"]
    schema = _schema_properties(key)
    for name, spec in pm.load_menu(key)["params"].items():
        if name in template:
            assert spec["default"] == template[name].get("default"), name
        else:
            assert spec["default"] == _upstream_default(schema[name]), name
        if "upstream_default" in spec:
            assert spec["upstream_default"] == _upstream_default(schema[name]), name


@pytest.mark.parametrize("key", MENUS)
def test_enum_options_match_the_schema(key):
    schema = _schema_properties(key)
    for name, spec in pm.load_menu(key)["params"].items():
        if spec["type"] == "enum" and schema[name].get("enum"):
            assert {o for o in spec["allowed"] if o is not None} == set(schema[name]["enum"]), name


@pytest.mark.parametrize("key", MENUS)
def test_every_template_parameter_stays_sendable(key):
    template = set(load_pipeline_context(key)["params"])
    assert template <= agent_param_names(key)
    assert set(pm.menu_params(key)) <= agent_param_names(key)


@pytest.mark.parametrize("key", MENUS)
def test_a_suggested_value_has_the_parameter_type(key):
    """Every non-path change_when value must pass the same check a model's proposal gets."""
    for name, spec in pm.load_menu(key)["params"].items():
        for reason in spec.get("change_when") or []:
            if spec["type"] == "path":
                assert reason["value"] == "ask", name
                continue
            _, why = pm.coerce_value(spec, reason["value"])
            assert why is None, (name, reason["value"], why)


@pytest.mark.parametrize("key", MENUS)
def test_suggested_strings_pass_the_launchers_own_check(key):
    """A suggestion the launcher would refuse (shell characters, a non-flag *_args token) misleads."""
    for name, spec in pm.load_menu(key)["params"].items():
        if spec["type"] in ("path", "boolean"):
            continue
        for reason in spec.get("change_when") or []:
            if reason["value"] is None:
                continue
            _, errors, _ = build_run_params(key, {name: reason["value"]}, None)
            assert not [e for e in errors if name in e], (name, errors)


def test_a_path_must_be_ask_only(tmp_path, monkeypatch):
    bad = {"params": {"x": {"type": "path", "risk": "silent", "does": "a file", "default": None}}}
    monkeypatch.setattr(pm, "MENU_DIR", tmp_path)
    (tmp_path / "demo.json").write_text(json.dumps(bad))
    pm.load_menu.cache_clear()
    try:
        with pytest.raises(pm.ParamMenuError, match="ask_only"):
            pm.load_menu("demo")
    finally:
        pm.load_menu.cache_clear()


@pytest.mark.parametrize("spec,value,want", [
    ({"type": "boolean"}, "true", True),
    ({"type": "boolean"}, "No", False),
    ({"type": "boolean"}, False, False),
    ({"type": "integer"}, "23", 23),
    ({"type": "integer"}, 23.0, 23),
    ({"type": "number"}, "0.7", 0.7),
    ({"type": "number"}, 5, 5),
    ({"type": "enum", "allowed": [None, 1, 2]}, "1", 1),
    ({"type": "enum", "allowed": ["salmon", "kallisto", None]}, "null", None),
    ({"type": "string"}, "--noLengthCorrection", "--noLengthCorrection"),
])
def test_coerce_value_takes_what_a_model_sends(spec, value, want):
    got, why = pm.coerce_value(spec, value)
    assert why is None and got == want and type(got) is type(want)


@pytest.mark.parametrize("spec,value", [
    ({"type": "boolean"}, "maybe"),
    ({"type": "integer"}, "23.5"),
    ({"type": "integer"}, True),
    ({"type": "number"}, "fast"),
    ({"type": "enum", "allowed": ["trimgalore", "fastp"]}, "cutadapt"),
    ({"type": "string"}, {"a": 1}),
    ({"type": "path", "ask_only": True}, "/net/x.fa"),
])
def test_coerce_value_refuses_the_wrong_type(spec, value):
    got, why = pm.coerce_value(spec, value)
    assert got is None and why


def test_build_run_params_types_a_menu_only_parameter():
    merged, errors, _ = build_run_params("rnaseq", {"pseudo_aligner_kmer_size": "23", "skip_preseq": "false"}, None)
    assert errors == []
    assert merged["pseudo_aligner_kmer_size"] == 23 and merged["skip_preseq"] is False


def test_build_run_params_refuses_a_mistyped_menu_only_parameter():
    _, errors, status = build_run_params("rnaseq", {"min_mapped_reads": "most"}, None)
    assert status == "invalid" and any("min_mapped_reads" in e for e in errors)


def test_rendered_menu_carries_guidance_and_every_parameter():
    text = pm.render_menu("rnaseq")
    assert text.startswith("## PARAMETER MENU: nf-core/rnaseq 3.18.0")
    assert "ask_only" in text and "silent" in text
    for name in pm.menu_params("rnaseq"):
        assert f"\n{name}: " in text
