import asyncio
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from doa import config, quota
from doa.activities import build_argv, builder_create_argv, docker_host, local_build
from doa.cli import build_parser
from doa.models import BuildSpec, SourceInfo


def _src(**kw) -> SourceInfo:
    base = dict(full_repo="acme-org/api-gateway", repo="api-gateway", ref="develop",
                sha="9b838f4fa2038097f58d298cd3d80783cf25da5b", ref_id="9b838f4", branch_env="develop",
                cicd={"PORT": "8010"}, cicd_path="cicd/cicd.json", image="acme/api-gateway:9b838f4")
    base.update(kw)
    return SourceInfo(**base)


def _base_overrides(tmp_path, *extra):
    config.set_overrides([
        "GITHUB_ORG=acme-org", "GITHUB_USER=bot", "GITHUB_TOKEN=ghp_test_token_value_000000",
        "DOCKERHUB_ORG=acme", "DOCKERHUB_USER=ci", "DOCKERHUB_TOKEN=dckr_test_token_value_0000",
        "CLOUD_BUILDER=acme/default-builder", f"DOA_LOG_DIR={tmp_path / 'logs'}",
        "BUILD_NETRC=/nonexistent/netrc", "GIT_CONTEXT=https", *extra,
    ])


# ───────────────────────── argv & builder ─────────────────────────
def test_local_argv_uses_local_builder_without_cloud_resource_flags(tmp_path):
    _base_overrides(tmp_path, "BUILDX_BIN=/opt/buildx", "LOCAL_BUILDER=doa-local")
    argv = build_argv(BuildSpec(source=_src(), platform="linux/amd64", build_args=[], mode="local"), config.settings())
    assert argv[:6] == ["/opt/buildx", "build", "--builder", "doa-local", "--progress=plain", "--no-cache"]
    assert "--memory" not in argv and "--cpu-quota" not in argv
    assert argv[-6:] == ["-t", "acme/api-gateway:9b838f4", "--push", "-f", "Dockerfile",
                         "https://github.com/acme-org/api-gateway.git#develop"]
    assert "ghp_test_token_value" not in " ".join(argv)


def test_cloud_argv_is_unchanged_by_default(tmp_path):
    _base_overrides(tmp_path, "BUILDX_BIN=/opt/buildx")
    argv = build_argv(BuildSpec(source=_src(), platform="linux/amd64", build_args=[]), config.settings())
    assert argv[3] == "cloud-acme-default-builder" and "--memory" in argv


def test_local_builder_is_docker_container_with_resource_limits(tmp_path):
    _base_overrides(tmp_path, "BUILDX_BIN=/opt/buildx", "BUILD_MEMORY=6g")
    assert builder_create_argv(config.settings(), "local") == [
        "/opt/buildx", "create", "--name", "doa-local", "--driver", "docker-container",
        "--driver-opt", "memory=6g", "--driver-opt", "cpu-period=100000", "--driver-opt", "cpu-quota=200000"]
    assert builder_create_argv(config.settings(), "cloud")[2:4] == ["--driver", "cloud"]


def test_build_mode_defaults_to_cloud():
    assert config.settings().build_mode == "cloud"


def test_cli_local_and_cloud_flags_are_exclusive():
    a = build_parser().parse_args(["build", "svc", "develop", "--local"])
    assert a.local and not a.cloud
    with pytest.raises(SystemExit):
        build_parser().parse_args(["build", "svc", "develop", "--local", "--cloud"])


# ───────────────────────── docker host ─────────────────────────
def _fake_bin(tmp_path, build_exit=0, build_msg="#2 DONE 0.1s", inspect_out="{}"):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "buildx.calls"
    (bindir / "docker").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = context ]; then echo unix:///tmp/fake-docker.sock; exit 0; fi\n'
        "cat >/dev/null\nexit 0\n")
    (bindir / "docker-buildx").write_text(
        "#!/bin/sh\n"
        f'echo "$DOCKER_HOST|$*" >> {record}\n'
        'case "$1" in\n'
        "  inspect) exit 1 ;;\n"
        "  create) exit 0 ;;\n"
        f"  build) echo '#1 [internal] load build definition'; echo '{build_msg}'; exit {build_exit} ;;\n"
        f"  imagetools) echo '{inspect_out}'; exit 0 ;;\n"
        "esac\nexit 0\n")
    for f in bindir.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return bindir, record


def test_docker_host_prefers_env_then_active_context(tmp_path, monkeypatch):
    bindir, _ = _fake_bin(tmp_path)
    env = {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}
    assert docker_host({**env, "DOCKER_HOST": "tcp://10.0.0.5:2376"}) == "tcp://10.0.0.5:2376"
    assert docker_host(env) == "unix:///tmp/fake-docker.sock"


# ───────────────────────── local_build sungguhan (tool palsu) ─────────────────────────
def _spec() -> BuildSpec:
    return BuildSpec(source=_src(), platform="linux/amd64", build_args=[])


def _run_local(tmp_path, monkeypatch, **fake):
    bindir, record = _fake_bin(tmp_path, **fake)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    _base_overrides(tmp_path, f"BUILDX_BIN={bindir / 'docker-buildx'}")
    return asyncio.run(ActivityEnvironment().run(local_build, _spec())), record


def test_local_build_creates_builder_and_builds_with_docker_host(tmp_path, monkeypatch):
    out, record = _run_local(tmp_path, monkeypatch)
    calls = record.read_text().splitlines()
    assert [c.split("|", 1)[1].split()[0] for c in calls] == ["inspect", "create", "build", "imagetools", "imagetools"]
    assert "--provenance=mode=min" in calls[2] and "--build-arg GITHUB" not in calls[2]
    assert out.security["scan"] == "ok" and out.security["secret_values_found"] == []
    assert all(c.startswith("unix:///tmp/fake-docker.sock|") for c in calls)
    assert "--driver docker-container" in calls[1] and "--builder doa-local" in calls[2]
    assert out.image == "acme/api-gateway:9b838f4" and "--builder doa-local" in out.argv
    log = open(out.log_path, encoding="utf-8").read()
    assert "=== doa local_build attempt=1" in log and "ghp_test_token_value" not in log


def test_local_build_failure_is_never_quota(tmp_path, monkeypatch):
    with pytest.raises(ApplicationError) as ei:
        _run_local(tmp_path, monkeypatch, build_exit=1, build_msg="ERROR: build minutes exhausted")
    assert ei.value.type == "BuildFailed"


# ───────────────────────── ringkasan kuota ─────────────────────────
def test_quota_summary_counts_local_builds_separately():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    recs = [quota.Record("a", now - timedelta(hours=1), "COMPLETED", {"build_min": 1.0}),
            quota.Record("b", now - timedelta(hours=2), "COMPLETED", {"local_min": 3.5})]
    u = quota.summarize(recs, since=now - timedelta(days=7), until=now)
    assert (u.built, u.minutes, u.local_builds, u.local_minutes, u.untracked) == (1, 1.0, 1, 3.5, 0)
    assert "build lokal      : 1 (3.5 menit" in "\n".join(quota.render(u, org="acme/x", plan_minutes=None))


LEGACY_DOCKERFILE = "FROM golang\nARG GITHUB_TOKEN\nRUN echo ${GITHUB_TOKEN} > ~/.netrc\nFROM alpine\n"


def test_unsafe_dockerfile_is_rejected_before_any_build(tmp_path, monkeypatch, dockerfiles):
    dockerfiles["Dockerfile"] = LEGACY_DOCKERFILE
    with pytest.raises(ApplicationError) as ei:
        _run_local(tmp_path, monkeypatch)
    assert ei.value.type == "UnsafeDockerfile" and ei.value.non_retryable
    assert "BuildKit secret" in ei.value.message
    record = tmp_path / "buildx.calls"
    assert not record.exists() or "build" not in record.read_text()     # menit build tidak terpakai


def test_secret_mount_dockerfile_builds(tmp_path, monkeypatch, dockerfiles):
    dockerfiles["Dockerfile"] = "FROM golang\nRUN --mount=type=secret,id=github_token go mod download\n"
    out, _ = _run_local(tmp_path, monkeypatch)
    assert out.security["dockerfile"] == {"credential_args": [], "used": [], "secret_mount": True}


def test_token_found_in_pushed_image_fails_as_secret_leak(tmp_path, monkeypatch):
    leak = '{"history":[{"created_by":"RUN |1 GITHUB_TOKEN=ghp_test_token_value_000000 /bin/sh -c make"}]}'
    with pytest.raises(ApplicationError) as ei:
        _run_local(tmp_path, monkeypatch, inspect_out=leak)
    assert ei.value.type == "SecretLeak" and "ghp_test_token_value" not in ei.value.message


def test_build_without_user_netrc_mounts_temp_netrc_then_removes_it(tmp_path, monkeypatch):
    """Worker di cluster tidak punya ~/.netrc: doa membuat netrc sementara (0600) untuk secret `netrc`."""
    bindir, record = _fake_bin(tmp_path)
    seen = tmp_path / "netrc.seen"
    (bindir / "docker-buildx").write_text(
        "#!/bin/sh\n"
        f'echo "$DOCKER_HOST|$*" >> {record}\n'
        'case "$1" in\n'
        "  inspect) exit 1 ;;\n"
        "  create) exit 0 ;;\n"
        "  build) for a; do case \"$a\" in id=netrc,src=*) p=\"${a#id=netrc,src=}\";\n"
        f"           echo \"$p\" > {seen}; ls -l \"$p\" | cut -c1-10 >> {seen}; cat \"$p\" >> {seen} ;; esac; done\n"
        "         echo '#2 DONE 0.1s'; exit 0 ;;\n"
        "  imagetools) echo '{}'; exit 0 ;;\n"
        "esac\nexit 0\n")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    _base_overrides(tmp_path, f"BUILDX_BIN={bindir / 'docker-buildx'}")
    out = asyncio.run(ActivityEnvironment().run(local_build, _spec()))
    path, mode, content = seen.read_text().splitlines()
    assert mode == "-rw-------"
    assert content == "machine github.com login bot password ghp_test_token_value_000000"
    assert not os.path.exists(path)                       # ikut terhapus bersama folder sementara
    build_call = [c for c in record.read_text().splitlines() if "|build " in c][0]
    assert f"id=netrc,src={path}" in build_call and "ghp_test_token_value" not in build_call
    assert "ghp_test_token_value" not in open(out.log_path, encoding="utf-8").read()


def test_user_netrc_file_wins_over_temp(tmp_path):
    user_netrc = tmp_path / "netrc"
    user_netrc.write_text("machine github.com login x password y\n")
    _base_overrides(tmp_path, f"BUILD_NETRC={user_netrc}")
    argv = build_argv(_spec(), config.settings(), netrc=str(tmp_path / "tmp-netrc"))
    assert f"id=netrc,src={user_netrc}" in argv and "tmp-netrc" not in " ".join(argv)


def test_temp_folder_removed_when_build_rejected_early(tmp_path, monkeypatch):
    import tempfile
    tdir = tmp_path / "t"
    tdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tdir))
    _base_overrides(tmp_path)
    spec = BuildSpec(source=_src(), platform="", build_args=["GITHUB_TOKEN=x"])
    with pytest.raises(ApplicationError):
        asyncio.run(ActivityEnvironment().run(local_build, spec))
    assert list(tdir.iterdir()) == []
