"""The informational regression time profile reads the runner's JUnit XML."""

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "regression_durations",
    Path(__file__).resolve().parents[1] / "scripts/release/regression_durations.py",
)
durations = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(durations)


def test_profile_reports_slowest_file_as_loadfile_floor(tmp_path):
    results = tmp_path / "results.xml"
    results.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.test_big" name="a" time="120"/>'
        '<testcase classname="tests.test_big" name="b" time="60"/>'
        '<testcase classname="tests.test_small.TestThing" name="c" time="60"/>'
        "</testsuite></testsuites>"
    )

    report = durations.summarise(results, top=5, workers=4)

    assert "Tests: 3 in 2 files; summed test time 4.0 min" in report
    assert "Ideal even split over 4 workers: 1.0 min" in report
    assert "Slowest single file (loadfile floor): 3.0 min" in report
    assert report.index("`tests/test_big.py`") < report.index("`tests/test_small.py`")
    assert "| `tests/test_big.py::a` | 120.00 |" in report


def test_missing_results_is_not_an_error(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["x", str(tmp_path / "absent.xml")])
    assert durations.main() == 0
    assert "nothing to summarise" in capsys.readouterr().out
