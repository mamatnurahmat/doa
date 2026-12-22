from doa import config, remote
from doa.activities import build_argv
from doa.models import BuildSpec, SourceInfo


def test_ref_id_rule_matches_bq():
    sha = "9b838f4fa2038097f58d298cd3d80783cf25da5b"
    assert remote.ref_id("develop", sha) == "9b838f4"
    assert remote.ref_id("v1.2.3", sha) == "v1.2.3"
    assert remote.ref_id("release-1", sha) == "9b838f4"


def test_env_from_ref_matches_bq():
    fe = ("*-fe-*", "*-web-*", "acme-mono-*")
    assert remote.env_from_ref("v2.0.0", "svc") == "production"
    assert remote.env_from_ref("develop", "svc") == "develop"
    assert remote.env_from_ref("staging", "svc") == "staging"
    assert remote.env_from_ref("sandbox", "svc") == "sandbox"
    assert remote.env_from_ref("main", "svc") == "staging"
    assert remote.env_from_ref("development", "svc-be-api") == "staging"
    assert remote.env_from_ref("development", "shop-fe-portal", fe) == "develop"
    assert remote.env_from_ref("development", "acme-mono-admin", fe) == "develop"


def _src(**kw) -> SourceInfo:
    base = dict(full_repo="acme-org/api-gateway", repo="api-gateway", ref="develop",
                sha="9b838f4fa2038097f58d298cd3d80783cf25da5b", ref_id="9b838f4", branch_env="develop",
                cicd={"PORT": "8010", "PROJECT": "demo"}, cicd_path="cicd/cicd.json",
                image="acme/api-gateway:9b838f4")
    base.update(kw)
    return SourceInfo(**base)


def test_build_argv_safe_mode(tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine github.com login x password y\n")
    config.set_overrides([f"BUILDX_BIN=/opt/buildx", "CLOUD_BUILDER=acme/default-builder",
                          f"BUILD_NETRC={netrc}"])
    argv = build_argv(BuildSpec(source=_src(), platform="linux/amd64", build_args=[]), config.settings())
    assert argv == [
        "/opt/buildx", "build", "--builder", "cloud-acme-default-builder", "--progress=plain", "--no-cache",
        "--provenance=mode=min",
        "--memory", "4g", "--cpu-period", "100000", "--cpu-quota", "200000", "--platform", "linux/amd64",
        "--secret", "id=GIT_AUTH_TOKEN,env=GIT_AUTH_TOKEN",
        "--secret", f"id=netrc,src={netrc}",
        "--secret", "id=github_user,env=GITHUB_USER", "--secret", "id=github_token,env=GITHUB_TOKEN",
        "--build-arg", "BRANCH=develop", "--build-arg", "PORT=8010", "--build-arg", "PROJECT=demo",
        "-t", "acme/api-gateway:9b838f4", "--push", "-f", "Dockerfile",
        "https://github.com/acme-org/api-gateway.git#develop",
    ]


def test_build_argv_never_contains_secret_values():
    config.set_overrides(["GITHUB_TOKEN=ghp_dummy_never_in_argv", "DOCKERHUB_TOKEN=dckr_pat_dummy_never",
                          "CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    argv = build_argv(BuildSpec(source=_src(), platform="", build_args=["EXTRA=1"]), config.settings())
    joined = " ".join(argv)
    assert "dummy_never" not in joined
    assert "--build-arg EXTRA=1" in joined and "id=netrc" not in joined


def test_ssh_context_and_branch_override():
    config.set_overrides(["GIT_CONTEXT=ssh", "CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    argv = build_argv(BuildSpec(source=_src(), platform="linux/amd64", build_args=["BRANCH=staging"]),
                      config.settings())
    assert argv[-1] == "git@github.com:acme-org/api-gateway.git#develop"
    assert "id=GIT_AUTH_TOKEN,env=GIT_AUTH_TOKEN" not in argv
    assert "BRANCH=develop" not in argv and "BRANCH=staging" in argv


def test_build_argv_never_sends_credentials_as_build_arg():
    config.set_overrides(["CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    argv = build_argv(BuildSpec(source=_src(), platform="", build_args=[]), config.settings())
    build_args = [argv[i + 1] for i, x in enumerate(argv) if x == "--build-arg"]
    assert not [b for b in build_args if "GITHUB" in b or "TOKEN" in b]
    assert "id=github_token,env=GITHUB_TOKEN" in argv and "--provenance=mode=min" in argv


def test_build_argv_rejects_credential_build_arg():
    import pytest
    from temporalio.exceptions import ApplicationError

    config.set_overrides(["CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    for arg in ("GITHUB_TOKEN=x", "NPM_TOKEN=x", "DB_PASSWORD=x", "GITHUB_USER=x", "MY_SECRET"):
        with pytest.raises(ApplicationError) as e:
            build_argv(BuildSpec(source=_src(), platform="", build_args=[arg]), config.settings())
        assert e.value.type == "UnsafeBuildArg" and e.value.non_retryable


def test_tag_build_sends_image_tag():
    config.set_overrides(["CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    src = _src(ref="v1.4.10", ref_id="v1.4.10", branch_env="production", image="acme/api-gateway:v1.4.10")
    argv = build_argv(BuildSpec(source=src, platform="", build_args=[]), config.settings())
    build_args = [argv[i + 1] for i, x in enumerate(argv) if x == "--build-arg"]
    assert build_args[:2] == ["BRANCH=production", "IMAGE_TAG=v1.4.10"]
    assert argv[-1].endswith("#v1.4.10")


def test_image_tag_not_sent_for_branch_and_user_value_wins():
    config.set_overrides(["CLOUD_BUILDER=acme/b", "BUILD_NETRC="])
    argv = build_argv(BuildSpec(source=_src(), platform="", build_args=[]), config.settings())
    assert not [a for a in argv if a.startswith("IMAGE_TAG=")]
    src = _src(ref="v1.4.4", ref_id="v1.4.4", branch_env="production", image="acme/api-gateway:v1.4.4")
    argv = build_argv(BuildSpec(source=src, platform="", build_args=["IMAGE_TAG=v1.4.4-sls"]),
                      config.settings())
    assert [a for a in argv if a.startswith("IMAGE_TAG=")] == ["IMAGE_TAG=v1.4.4-sls"]
