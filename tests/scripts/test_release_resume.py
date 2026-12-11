"""Retry a Stable Release from a stage: stage selection, reuse proof and test overlays."""
from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from scripts.releases import lanes as lane_set, resume, sequencer, stable
from scripts.releases.workflow_jobs import ROOT, WORKFLOWS

COMMIT = "a" * 40
OTHER = "b" * 40
CLAIM = "rc.2-v1.0.2"
BASE = "https://assets.example"
EPOCH = 1_800_000_000
RUNS = lane_set.jobs_to_run(lane_set.DEFAULT, "stable")
ALL_GREEN = {job: "success" for job in resume.JOB_STAGE}


def _plan(start, earlier=ALL_GREEN, rerun=()):
    return resume.plan(start=start, runs=RUNS, earlier=earlier, rerun=rerun)


def test_stage_reuses_every_earlier_stage_and_reruns_the_rest():
    chosen = _plan("smoke")
    assert "candidates-darwin-arm64" in chosen.reused and "candidates-win32-bundle" in chosen.reused
    assert {"smoke-darwin-arm64", "smoke-win32-x64", "ci", "install-e2e", "windows-packaged"} <= chosen.fresh
    assert not chosen.reused & chosen.fresh


def test_gates_reuse_every_job_and_switch_their_run_flags_off():
    chosen = _plan("gates")
    flags = chosen.jobs(RUNS)
    assert not chosen.fresh
    assert not any(flags[job] for job in chosen.reused)
    # Joins and planners stage nothing new, so they always run again.
    assert flags["candidate-manifest"] and flags["transitions-win32"] and flags["docker"]


def test_a_red_job_before_the_stage_refuses_the_retry():
    with pytest.raises(ValueError, match="retry --from build"):
        _plan("smoke", {**ALL_GREEN, "candidates-win32-x64": "failure"})


def test_failed_reuses_green_jobs_and_reruns_what_consumes_a_rebuilt_artifact():
    chosen = _plan("failed", {**ALL_GREEN, "candidates-win32-arm64": "failure", "install-e2e": "failure"})
    # The bundle assembles the rebuilt arm64 bytes, and the packaged arm upgrades into that bundle.
    assert {"candidates-win32-arm64", "candidates-win32-bundle", "smoke-win32-arm64",
            "windows-packaged", "install-e2e"} == chosen.fresh
    assert "smoke-win32-x64" in chosen.reused and "archive-inputs" in chosen.reused


def test_rerun_forces_a_green_job_to_run():
    chosen = _plan("failed", rerun=["install-e2e"])
    assert chosen.fresh == {"install-e2e"}
    with pytest.raises(ValueError, match="only"):
        _plan("failed", rerun=["publish-bundles"])


def test_archive_inputs_is_not_rerun_when_no_build_runs():
    chosen = _plan("acceptance", {job: r for job, r in ALL_GREEN.items() if job != "archive-inputs"})
    assert "archive-inputs" in chosen.reused


def test_call_results_read_the_jobs_listed_under_each_caller():
    rows = [
        {"name": "Full CI pipeline / tests (1)", "conclusion": "success"},
        {"name": "Full CI pipeline / lint", "conclusion": "failure"},
        {"name": "Smoke macOS arm64 dmg/zip (dmg) / smoke", "conclusion": "success"},
        {"name": "Build signed release candidates (darwin-arm64) / bundled darwin-arm64", "conclusion": "success"},
        {"name": "Build signed release candidates (darwin-arm64) / commit", "conclusion": "skipped"},
        {"name": "nix / build", "conclusion": "cancelled"},
    ]
    assert resume.call_result(rows, "Full CI pipeline") == "failure"
    assert resume.call_result(rows, "Smoke macOS arm64 dmg/zip") == "success"
    assert resume.call_result(rows, "Build signed release candidates (darwin-arm64)") == "success"
    assert resume.call_result(rows, "Build signed release candidates (win32-x64)") == "missing"
    assert resume.call_result(rows, "nix") == "failure"


def test_a_chained_retry_reads_a_reused_job_from_the_run_that_ran_it():
    names = {"ci": "Full CI pipeline", "install-e2e": "Install and update E2E"}
    retry = [{"name": "Full CI pipeline / tests", "conclusion": "skipped"},
             {"name": "Install and update E2E / leg", "conclusion": "success"}]
    first = [{"name": "Full CI pipeline / tests", "conclusion": "success"},
             {"name": "Install and update E2E / leg", "conclusion": "failure"}]
    results = resume.claim_results([retry, first], names)
    assert results["ci"] == "success" and results["install-e2e"] == "success"


def test_job_names_come_from_the_checked_in_workflow():
    names = resume.job_names((WORKFLOWS / ROOT).read_text(encoding="utf-8-sig"))
    assert names["ci"] == "Full CI pipeline"
    assert names["smoke-darwin-arm64"] == "Smoke macOS arm64 dmg/zip"
    assert names["nix"] == "nix"
    assert set(resume.JOB_STAGE) <= set(names)


def test_claim_runs_take_only_completed_runs_of_the_claim_up_to_the_chosen_one():
    path = ".github/workflows/stable-release.yml"
    rows = [{"id": 3, "display_title": f"Stable release {CLAIM}", "status": "completed", "path": path},
            {"id": 2, "display_title": f"Stable release {CLAIM}", "status": "in_progress", "path": path},
            {"id": 1, "display_title": f"Stable release {CLAIM}", "status": "completed", "path": path},
            {"id": 4, "display_title": "Stable release rc.1-v1.0.2", "status": "completed", "path": path}]
    found = resume.claim_runs(rows, title=f"Stable release {CLAIM}", upto=None)
    assert [row["id"] for row in found] == [3, 1]
    assert [row["id"] for row in resume.claim_runs(rows, title=f"Stable release {CLAIM}", upto=1)] == [1]


def test_gates_read_reused_jobs_as_passed_only_when_they_skipped():
    needs = {"admit": {"result": "success", "outputs": {"reused": json.dumps(["ci", "install-e2e"])}},
             "ci": {"result": "skipped"}, "install-e2e": {"result": "failure"}, "nix": {"result": "skipped"}}
    out = resume.apply_reuse(needs)
    assert out["ci"]["result"] == "success"
    assert out["install-e2e"]["result"] == "failure"
    assert out["nix"]["result"] == "skipped"
    with pytest.raises(ValueError):
        resume.apply_reuse({"admit": {"outputs": {"reused": '["publish-bundles"]'}}})


def test_the_stable_gate_passes_a_reused_job():
    needs = {"admit": {"result": "success", "outputs": {"reused": '["ci"]'}}, "ci": {"result": "skipped"}}
    stable.require_gate(resume.apply_reuse(needs), ["admit", "ci"], lanes=lane_set.DEFAULT)
    with pytest.raises(ValueError, match="ci=skipped"):
        stable.require_gate(needs, ["admit", "ci"], lanes=lane_set.DEFAULT)


# --- receipt validation ------------------------------------------------------------------------

def _darwin_receipt(commit=COMMIT):
    return {"schema": 2, "tag": "v1.0.2", "commit": commit, "releaseEpoch": EPOCH, "archive": CLAIM,
            "packages": [{"platform": "macos", "arch": "arm64", "tag": "v1.0.2", "commit": commit,
                          "version": "1.0.2", "teamId": "ABCDE12345", "identity": "com.nous.hermes",
                          "artifact": {"url": f"{BASE}/releases/tag/{CLAIM}/Hermes-arm64.zip",
                                       "sha256": "c" * 64}}]}


CLAIM_RECORD = {"claim_tag": CLAIM, "tag": "v1.0.2", "commit": COMMIT, "claim_epoch": EPOCH}


def _verify(reused, fresh=(), *, staged=("darwin-arm64",), receipt=None, handoff_commit=COMMIT):
    data = (json.dumps(receipt or _darwin_receipt(), sort_keys=True, indent=2) + "\n").encode()
    return resume.verify_artifacts(
        reused, fresh, runs=RUNS, lanes=lane_set.DEFAULT, claim=CLAIM_RECORD, public_base=BASE,
        read_handoff=lambda name: ({"tag": CLAIM, "commit": handoff_commit, "name": name}
                                   if name in staged else None),
        read_bytes=lambda url: data), data


def test_a_reused_build_outputs_its_pinned_group_receipt():
    outputs, data = _verify(["candidates-darwin-arm64"])
    assert outputs == {"darwin-arm64-receipt-url": f"{BASE}/releases/tag/{CLAIM}/darwin-arm64-receipt.json",
                       "darwin-arm64-receipt-sha256": hashlib.sha256(data).hexdigest()}


def test_a_receipt_for_another_commit_is_refused():
    with pytest.raises(ValueError):
        _verify(["candidates-darwin-arm64"], receipt=_darwin_receipt(OTHER))
    with pytest.raises(ValueError, match="another release"):
        _verify(["candidates-darwin-arm64"], handoff_commit=OTHER)


def test_a_reused_build_needs_its_staged_handoff():
    with pytest.raises(ValueError, match="not staged"):
        _verify(["candidates-darwin-arm64"], staged=())


def test_a_staged_build_cannot_run_again():
    with pytest.raises(ValueError, match="immutable"):
        _verify([], ["candidates-darwin-arm64"])
    assert _verify([], ["candidates-darwin-arm64"], staged=())[0] == {}


def test_receipt_reads_retry_a_blip_and_stay_on_the_release_origin():
    import io
    import urllib.error

    calls = []

    def opener(url, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.URLError("reset")
        return io.BytesIO(b"{}")

    assert resume.read_public_bytes(f"{BASE}/r.json", BASE, opener=opener, sleep=lambda _s: None) == b"{}"
    assert calls == [20, 20]
    with pytest.raises(ValueError, match="origin"):
        resume.read_public_bytes("https://evil.example/r.json", BASE, opener=opener)


# --- test overlay ------------------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, encoding="utf-8").strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.test")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("old\n")
    (tmp_path / "tests" / "test_b.py").write_text("old\n")
    (tmp_path / "app.py").write_text("release\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "release")
    release = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tests" / "test_a.py").write_text("fixed\n")
    (tmp_path / "tests" / "test_b.py").write_text("fixed\n")
    (tmp_path / "app.py").write_text("newer product\n")
    _git(tmp_path, "commit", "-qam", "fix")
    return tmp_path, release


def _run_in(repo):
    def run(argv):
        if argv[:2] == ["git", "fetch"]:
            return ""
        return subprocess.check_output(argv, cwd=repo, text=True, encoding="utf-8").strip()
    return run


def test_overlay_takes_only_tests_from_the_fix_and_admission_accepts_it(repo, tmp_path_factory):
    path, release = repo
    index = str(tmp_path_factory.mktemp("index") / "index")
    overlay = resume.make_overlay(path, release, "HEAD", ["tests/test_a.py"], index_file=index)
    assert _git(path, "show", f"{overlay}:app.py") == "release"
    assert _git(path, "show", f"{overlay}:tests/test_a.py") == "fixed"
    assert _git(path, "show", f"{overlay}:tests/test_b.py") == "old"
    assert resume.validate_overlay(release, overlay, _run_in(path)) == overlay


def test_admission_refuses_an_overlay_that_changes_product_code(repo):
    path, release = repo
    with pytest.raises(ValueError, match="product code"):
        resume.validate_overlay(release, _git(path, "rev-parse", "HEAD"), _run_in(path))
    with pytest.raises(ValueError, match="outside"):
        resume.overlay_paths(["app.py"])


def test_retest_refs_count_per_claim():
    assert resume.retest_ref(CLAIM, [f"retest-{CLAIM}-1", f"retest-{CLAIM}-3", "retest-rc.1-v1.0.2-9"]) \
        == f"retest-{CLAIM}-4"


def test_dispatch_names_the_same_claim_on_main():
    command = resume.dispatch_command("o/r", CLAIM, start="failed", reuse_run=7, rerun=["ci"], test_commit=COMMIT)
    assert command[:8] == ["gh", "workflow", "run", "stable-release.yml", "--ref", "main", "--repo", "o/r"]
    assert f"tag={CLAIM}" in command and "resume-from=failed" in command and "reuse-run=7" in command
    assert "rerun=ci" in command and f"test-commit={COMMIT}" in command


# --- one claim, several runs -------------------------------------------------------------------

def test_the_sequencer_judges_a_claim_by_its_newest_run():
    runs = [{"id": 10, "run_attempt": 3, "status": "completed", "conclusion": "failure"},
            {"id": 11, "run_attempt": 1, "status": "completed", "conclusion": "success"}]
    assert sequencer.classify_runs(runs, has_draft=True) == ("green", None)
    runs[1].update(status="in_progress", conclusion=None)
    assert sequencer.classify_runs(runs, has_draft=True) == ("running", None)
