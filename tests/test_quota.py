import asyncio
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from doa import config, quota
from doa.activities import TRANSIENT, cloud_build, quota_line
from doa.models import BuildSpec, SourceInfo

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=7)


# ───────────────────────── klasifikasi pesan ─────────────────────────
def test_quota_line_detects_quota_phrase_in_tail_only():
    assert quota_line(["#3 pulling", "ERROR: build minutes exhausted for this org"]).startswith("ERROR")
    assert quota_line(["build minutes exhausted"] + ["baris biasa"] * 6) == ""   # di luar 5 baris terakhir


def test_quota_line_ignores_transient_and_plain_failures():
    for pat in TRANSIENT:
        assert quota_line([f"ERROR: {pat}"]) == ""
    assert quota_line(["ERROR: exit code 1", "context deadline exceeded"]) == ""


# ───────────────────────── ringkasan ─────────────────────────
def rec(wid, hours_ago, status, memo):
    return quota.Record(wid, NOW - timedelta(hours=hours_ago), status, memo)


def test_summarize_counts_each_outcome():
    records = [
        rec("a", 1, "COMPLETED", {"build_min": 0.42, "outcome": "built"}),
        rec("b", 2, "COMPLETED", {"build_min": 1.5}),
        rec("c", 3, "COMPLETED", {"outcome": "skipped"}),
        rec("d", 4, "FAILED", {"outcome": "failed"}),
        rec("e", 5, "FAILED", {"outcome": "quota", "detail": "kuota habis"}),
        rec("f", 6, "RUNNING", {}),
        rec("g", 7, "COMPLETED", {}),                       # tanpa memo (versi lama)
        rec("old", 24 * 8, "COMPLETED", {"build_min": 9}),  # di luar jendela 7 hari
    ]
    u = quota.summarize(records, since=SINCE, until=NOW)
    assert (u.built, round(u.minutes, 2), u.skipped, u.failed, u.running, u.untracked) == (2, 1.92, 1, 1, 1, 1)
    assert [h.workflow_id for h in u.quota] == ["e"] and u.quota[0].detail == "kuota habis"


def test_render_shows_dashboard_plan_and_quota_hits():
    u = quota.summarize([rec("e", 2, "FAILED", {"outcome": "quota", "detail": "build minutes exhausted"}),
                         rec("a", 1, "COMPLETED", {"build_min": 30})], since=SINCE, until=NOW)
    text = "\n".join(quota.render(u, org="acme/default", plan_minutes=300))
    assert quota.DASHBOARD in text
    assert "30.0 menit" in text and "10% kuota bulanan" in text
    assert "terhenti kuota" in text and "build minutes exhausted" in text
    assert "doa config set CLOUD_MINUTES_PLAN" not in text


def test_render_asks_for_plan_when_missing():
    text = "\n".join(quota.render(quota.Usage(since=SINCE, until=NOW), org="acme/default", plan_minutes=None))
    assert "belum diisi" in text and "terhenti kuota   : 0" in text


def test_plan_key_is_a_known_build_setting():
    assert "CLOUD_MINUTES_PLAN" in config.KEY_NAMES
    assert config.values().get("CLOUD_MINUTES_PLAN", "") == ""


# ───────────────────────── jalur cloud_build sungguhan (buildx palsu) ─────────────────────────
def _fake_tools(tmp_path, build_message: str, build_exit: int = 1):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
    buildx = bindir / "docker-buildx"
    buildx.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  inspect) exit 0 ;;\n"
        f"  build) echo '#1 [internal] load build definition'; echo '{build_message}'; exit {build_exit} ;;\n"
        "esac\nexit 0\n")
    for f in (docker, buildx):
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return bindir, buildx


def _spec() -> BuildSpec:
    src = SourceInfo(full_repo="acme-org/api-gateway", repo="api-gateway", ref="develop",
                     sha="9b838f4fa2038097f58d298cd3d80783cf25da5b", ref_id="9b838f4", branch_env="develop",
                     cicd={}, cicd_path="", image="acme/api-gateway:9b838f4")
    return BuildSpec(source=src, platform="linux/amd64", build_args=[])


def _run_cloud_build(tmp_path, monkeypatch, message: str):
    bindir, buildx = _fake_tools(tmp_path, message)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    config.set_overrides([
        "GITHUB_ORG=acme-org", "GITHUB_USER=bot", "GITHUB_TOKEN=ghp_test_token_value_000000",
        "DOCKERHUB_ORG=acme", "DOCKERHUB_USER=ci", "DOCKERHUB_TOKEN=dckr_test_token_value_0000",
        "CLOUD_BUILDER=acme/default-builder", f"BUILDX_BIN={buildx}",
        f"DOA_LOG_DIR={tmp_path / 'logs'}", "BUILD_NETRC=/nonexistent/netrc", "GIT_CONTEXT=https",
    ])
    return asyncio.run(ActivityEnvironment().run(cloud_build, _spec()))


def test_cloud_build_quota_error_is_non_retryable_quota_type(tmp_path, monkeypatch):
    with pytest.raises(ApplicationError) as ei:
        _run_cloud_build(tmp_path, monkeypatch, "ERROR: failed to solve: build minutes exhausted for this organization")
    err = ei.value
    assert err.type == "QuotaExceeded" and err.non_retryable
    assert "kuota Docker Build Cloud" in str(err) and "build minutes exhausted" in str(err)
    assert "ghp_test_token_value" not in str(err)


def test_cloud_build_transient_error_still_retryable(tmp_path, monkeypatch):
    with pytest.raises(ApplicationError) as ei:
        _run_cloud_build(tmp_path, monkeypatch, "ERROR: failed to solve: i/o timeout")
    assert ei.value.type == "TransientBuildError" and not ei.value.non_retryable


def test_cloud_build_other_failure_is_build_failed(tmp_path, monkeypatch):
    with pytest.raises(ApplicationError) as ei:
        _run_cloud_build(tmp_path, monkeypatch, "ERROR: process \"/bin/sh -c npm test\" did not complete")
    assert ei.value.type == "BuildFailed" and ei.value.non_retryable
