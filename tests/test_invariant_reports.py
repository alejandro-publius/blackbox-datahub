"""The preflight and runtime paths must reject apparently green partial reports."""

import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from blackbox import invariants, warehouse


def fixture_suite():
    suite = ET.Element("testsuite", tests="32", errors="0", failures="0", skipped="0")
    for name in sorted(invariants.EXPECTED):
        ET.SubElement(suite, "testcase", name=name, classname=invariants.CLASS)
    return suite


def read(suite, path):
    ET.ElementTree(suite).write(path)
    return invariants.read_invariant_report(path)


@pytest.mark.parametrize("wrap", [False, True])
def test_green_fixture(wrap, tmp_path):
    suite = fixture_suite()
    if wrap:
        root = ET.Element("testsuites")
        root.append(suite)
        suite = root
    assert invariants.all_invariants_passed(read(suite, tmp_path / "counts.xml"))


@pytest.mark.parametrize("change", ["missing", "duplicate", "replaced", "class", "skipped", "extra", "multi"])
def test_rejects_green_summary_with_inconsistent_details(change, tmp_path):
    suite = fixture_suite()
    if change == "missing":
        suite.remove(suite[0])
    elif change == "duplicate":
        suite[0].set("name", suite[1].get("name"))
    elif change == "replaced":
        suite[0].set("name", "test_always_true")
    elif change == "class":
        suite[0].set("classname", "unrelated")
    elif change == "skipped":
        ET.SubElement(suite[0], "skipped")
    elif change == "extra":
        ET.SubElement(suite, "testcase", name="extra", classname=invariants.CLASS)
    else:
        root = ET.Element("testsuites")
        root.extend([suite, fixture_suite()])
        suite = root
    report = read(suite, tmp_path / "counts.xml")
    assert report.failures
    assert not invariants.all_invariants_passed(report)


@pytest.mark.parametrize("tag", ["skipped", "failure", "error"])
def test_keeps_details_on_an_unsuccessful_run(tag, tmp_path):
    suite = fixture_suite()
    suite.set(tag if tag == "skipped" else tag + "s", "1")
    ET.SubElement(suite[0], tag, message="trial")
    result = read(suite, tmp_path / "counts.xml")
    assert not invariants.all_invariants_passed(result)
    assert result.passed == 31
    if tag != "skipped":
        assert result.failed == 1 and result.failures[0].message == "trial"


def test_malformed_report(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text("<broken")
    assert not invariants.all_invariants_passed(invariants.read_invariant_report(path))


@pytest.mark.parametrize("kind", ["normal", "duplicate", "empty", "skipped", "conflict"])
def test_unit_summary_accepts_only_distinct_passing_cases(kind, tmp_path):
    path = tmp_path / "unit.xml"
    suite = ET.Element("testsuite", tests="2", errors="0", failures="0", skipped="0")
    if kind == "empty":
        suite.set("tests", "0")
    else:
        ET.SubElement(suite, "testcase", classname="first", name="case")
        other = "first" if kind == "duplicate" else "second"
        case = ET.SubElement(suite, "testcase", classname=other, name="case")
        if kind in {"skipped", "conflict"}:
            suite.set("skipped", "1")
            ET.SubElement(case, "skipped")
        if kind == "conflict":
            ET.SubElement(case, "failure")
    ET.ElementTree(suite).write(path)
    report = invariants.read_unit_report(path)
    assert (report.total > 0 and report.passed == report.total) == (kind == "normal")
    assert not invariants.all_invariants_passed(invariants.read_invariant_report(path))


@pytest.mark.parametrize("exit_code", [0, 1, 3])
def test_runner_checks_exit_and_cleans_up(monkeypatch, exit_code):
    paths = []

    def mock_run(args, **_):
        path = Path(args[-1].split("=", 1)[1])
        paths.append(path)
        ET.ElementTree(fixture_suite()).write(path)
        return subprocess.CompletedProcess(args, exit_code)

    monkeypatch.setattr(warehouse.subprocess, "run", mock_run)
    report = warehouse.run_invariants()
    assert invariants.all_invariants_passed(report) == (exit_code == 0)
    assert paths and not paths[0].exists()
