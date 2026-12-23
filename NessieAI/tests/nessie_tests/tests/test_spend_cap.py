"""`--max-usd` on a normal run: one cap over every case file of a launch."""
import json

import pytest

from NessieAI import paths
from NessieAI.tests.e2e.catalog import Turn, Variant
from NessieAI.tests.nessie_tests import runner
from NessieAI.tests.nessie_tests.manifest import NessieManifestEntry

# Per-case costs of a real six-file launch (production, 29 Nov 2026) that passed its $22 cap; numbers only.
REAL = [
    [0.5217, 0.3504],
    [0.1518, 0.6067],
    [0.117, 0.4957],
    [0.5349, 0.2699, 2.14, 0.3298],
    [0.2662, 0.2915, 0.147, 0.1607, 0.1437, 0.1436, 0.1308, 0.1681, 0.1174, 0.129, 0.2741, 0.1547, 0.2016, 0.1687, 0.4141, 0.1251, 0.3341, 0.4608, 0.1737, 0.1792, 0.1513, 0.1358, 0.3047, 0.1142, 0.1611, 0.193, 0.3524, 0.1035, 0.1732, 0.3046],
    [0.1406, 0.1493, 0.1403, 0.1442, 0.1487, 0.642, 0.2781, 0.1224, 0.1853, 0.1547, 0.1437, 0.1218, 0.1221, 0.1506, 0.3113, 0.3614, 2.9142, 1.9788, 0.1385, 0.2462, 0.4964, 0.3983, 0.456, 0.2835, 0.5068, 0.1626],
]
# A made-up launch: cheap cases, then dearer ones, three files.
OTHER = [[0.2] * 10, [1.7, 0.1, 1.7], [0.4] * 20]


def launch(tmp_path, monkeypatch, files, cap, spend_file=True):
    """One run_suite per file, as a launch does. (costs of the cases that ran, ids not run, manifests)."""
    ran, manifests = [], []
    path = tmp_path / "spend.json"
    path.write_text('{"spent": 0, "largest": 0}')
    for n, costs in enumerate(files):
        vs = [Variant(family="f", id=f"c{n}.{i}", name="x", turns=[Turn(label="m", query="q")])
              for i in range(len(costs))]
        by_id = dict(zip((v.id for v in vs), costs))
        monkeypatch.setattr(runner.corpus, "select", lambda *a, _v=vs, **k: _v)

        def fake(v, _c=by_id, **k):
            ran.append(_c[v.id])
            return NessieManifestEntry(id=v.id, family="f", tier="route", status="passed",
                                       cost=_c[v.id], turns_sent=1)
        monkeypatch.setattr(runner, "run_case", fake)
        manifests.append(runner.run_suite(
            base_url="http://x", auth_header="x", tier="route", corpus_path=paths.NESSIE_CORPUS,
            out_dir=tmp_path / str(n), post_query=lambda b: {}, get_progress=lambda t: {},
            max_usd=cap, spend_file=path if spend_file and cap is not None else None))
    return ran, [i for m in manifests for i in m.not_run], manifests


@pytest.mark.parametrize("files, cap", [(REAL, 22.0), (OTHER, 6.0)], ids=["real", "made-up"])
def test_the_launch_ends_at_or_under_the_cap(tmp_path, monkeypatch, files, cap):
    ran, not_run, manifests = launch(tmp_path, monkeypatch, files, cap)
    total = sum(len(f) for f in files)
    assert sum(ran) <= cap, f"ran {len(ran)} of {total}, spent ${sum(ran):.3f}"
    assert not_run and len(ran) + len(not_run) == total
    assert manifests[-1].budget_stop.startswith("stopped on budget")
    assert not_run[-1] in (tmp_path / str(len(files) - 1) / "report.html").read_text()


def test_with_no_cap_every_case_runs(tmp_path, monkeypatch):
    ran, not_run, manifests = launch(tmp_path, monkeypatch, OTHER, None)
    assert len(ran) == 33 and not not_run and all(m.budget_stop is None for m in manifests)
    assert "stopped on budget" not in (tmp_path / "0" / "report.html").read_text()


def test_an_unmeasured_case_is_not_free_and_a_spent_cap_runs_nothing_later(tmp_path, monkeypatch):
    # cap $1.20: $0.60, then an unmeasured case charged $0.50; nothing more fits, in this file or the next
    ran, not_run, _ = launch(tmp_path, monkeypatch, [[0.6, None, 0.1], [0.1]], 1.2)
    assert ran == [0.6, None] and len(not_run) == 2
    assert json.loads((tmp_path / "spend.json").read_text())["spent"] == pytest.approx(1.1)


@pytest.mark.parametrize("content", [None, "", "not json", "{}", '{"spent": NaN, "largest": 0}'])
def test_a_lost_spend_file_stops_the_run_instead_of_starting_from_zero(tmp_path, content):
    path = tmp_path / "spend.json"
    if content is not None:
        path.write_text(content)
    cap = runner.SpendCap(22.0, path)
    assert cap.refuses() and "missing or unreadable" in cap.stop
    assert path.exists() == (content is not None)


def test_every_turn_of_a_case_is_charged():
    cap = runner.SpendCap(5.0)
    turn = runner.TurnMeta(turn="m", cost=0.01, partial=True)
    free = runner.TurnMeta(turn="m", cost=None, partial=True)
    cap.add(NessieManifestEntry(id="a", family="f", tier="full", status="error",
                                turns_meta=[turn, free], turns_sent=3))
    assert cap.spent == pytest.approx(1.5)   # partial, unmeasured, and the turn whose driver raised


def test_a_consistency_group_is_one_case_and_is_never_stopped_inside(tmp_path, monkeypatch):
    from NessieAI.tests.nessie_tests import consistency
    monkeypatch.setattr(runner.corpus, "select", lambda *a, **k: [])
    monkeypatch.setattr(runner.corpus, "load_consistency_groups",
                        lambda p: [{"id": "g1", "queries": []}, {"id": "g2", "queries": []}])
    ran = []

    def fake_group(g, drive):
        ran.append(g["id"])
        raise RuntimeError("boom")   # an errored group: no turn sent, so nothing is charged
    monkeypatch.setattr(consistency, "run_group", fake_group)
    path = tmp_path / "spend.json"
    path.write_text('{"spent": 0.9, "largest": 0}')
    m = runner.run_suite(base_url="http://x", auth_header="x", tier="route", corpus_path=paths.NESSIE_CORPUS,
                         out_dir=tmp_path, post_query=lambda b: {}, get_progress=lambda t: {},
                         run_consistency=True, max_usd=1.0, spend_file=path)
    assert ran == [] and m.not_run == ["g1", "g2"]


def test_a_case_the_harness_died_in_counts_at_its_reserve(tmp_path, monkeypatch):
    def killed(v, **k):
        raise KeyboardInterrupt
    vs = [Variant(family="f", id="c.0", name="x", turns=[Turn(label="m", query="q")])]
    monkeypatch.setattr(runner.corpus, "select", lambda *a, **k: vs)
    monkeypatch.setattr(runner, "run_case", killed)
    path = tmp_path / "spend.json"
    path.write_text('{"spent": 1.0, "largest": 2.0}')
    with pytest.raises(KeyboardInterrupt):
        runner.run_suite(base_url="http://x", auth_header="x", tier="route", corpus_path=paths.NESSIE_CORPUS,
                         out_dir=tmp_path, post_query=lambda b: {}, get_progress=lambda t: {},
                         max_usd=9.0, spend_file=path)
    after = runner.SpendCap(9.0, path)   # the next file of the launch
    assert after.spent == pytest.approx(3.0) and after.largest == 2.0
    assert not after.refuses() and runner.SpendCap(9.0, path).spent == pytest.approx(5.0)
    after.add(NessieManifestEntry(id="a", family="f", tier="full", status="passed", cost=0.25, turns_sent=1))
    assert runner.SpendCap(9.0, path).spent == pytest.approx(3.25)   # a finished case leaves no open mark
