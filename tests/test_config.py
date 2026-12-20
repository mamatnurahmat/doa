import stat
from pathlib import Path

import pytest

from doa import config

ROOT = Path(__file__).resolve().parents[1]


def test_precedence_default_file_env_inline(monkeypatch):
    assert config.resolved()["BUILD_MEMORY"] == ("4g", "default")
    config.write_env({"BUILD_MEMORY": "6g"})
    assert config.resolved()["BUILD_MEMORY"] == ("6g", "file")
    monkeypatch.setenv("BUILD_MEMORY", "8g")
    assert config.resolved()["BUILD_MEMORY"] == ("8g", "env")
    config.set_overrides(["BUILD_MEMORY=16g"])
    assert config.resolved()["BUILD_MEMORY"] == ("16g", "inline")


def test_unknown_inline_key_rejected():
    with pytest.raises(config.ConfigError):
        config.set_overrides(["NOT_A_KEY=1"])
    with pytest.raises(config.ConfigError):
        config.set_overrides(["MISSING_EQUALS"])


def test_write_env_is_private_and_backed_up():
    p = config.write_env({"GITHUB_TOKEN": "ghp_dummy_replace_me"})
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    config.write_env({"GITHUB_TOKEN": "ghp_dummy_second"})
    baks = list(p.parent.glob(".env.bak-*"))
    assert baks and all(stat.S_IMODE(b.stat().st_mode) == 0o600 for b in baks)
    assert config.read_file()["GITHUB_TOKEN"] == "ghp_dummy_second"


def test_secret_masked_and_required():
    assert config.mask("GITHUB_TOKEN", "abcdef") == "****** (6 karakter)"
    assert config.mask("GITHUB_ORG", "acme") == "acme"
    with pytest.raises(config.ConfigError):
        config.secret("DOCKERHUB_TOKEN")
    assert "GITHUB_TOKEN" in config.missing_required()


def test_migrate_from_bq(tmp_path):
    bq = tmp_path / "bq.env"
    bq.write_text(
        "GITHUB_ORG=acme-org\nGITHUB_USER=octo\nGITHUB_TOKEN=ghp_dummy_bq\n"
        "REGISTRY_URL=acme\nDOCKERHUB_USER=acme-ci\nDOCKERHUB_TOKEN=dckr_pat_dummy\n"
        "DEFAULT_MEMORY=8g\nDEFAULT_CPU_QUOTA=400000\nGH_CLI=false\nPB_API_PASS=ignored\n"
    )
    vals, notes = config.from_bq(bq, use_gh=False)
    assert vals["DOCKERHUB_ORG"] == "acme"                     # dari REGISTRY_URL
    assert vals["BUILD_MEMORY"] == "8g" and vals["BUILD_CPU_QUOTA"] == "400000"
    assert "PB_API_PASS" not in vals
    out = config.migrate([vals], {"CLOUD_BUILDER": "acme/builder"})
    saved = config.read_file(out)
    assert saved["GITHUB_TOKEN"] == "ghp_dummy_bq" and saved["CLOUD_BUILDER"] == "acme/builder"
    assert config.missing_required(saved) == []
    assert notes


def test_migrate_keeps_existing_values():
    config.write_env({"KUBE_CONTEXT": "dev-cluster"})
    config.migrate([{"GITHUB_ORG": "acme-org", "UNKNOWN": "x"}])
    saved = config.read_file()
    assert saved["KUBE_CONTEXT"] == "dev-cluster" and saved["GITHUB_ORG"] == "acme-org"
    assert "UNKNOWN" not in saved


def test_env_example_lists_every_key_with_dummy_secrets():
    example = config.read_file(ROOT / ".env.example")
    assert set(example) == set(config.KEY_NAMES)
    for k in config.KEYS:
        if k.secret:
            assert "dummy" in example[k.name], f"{k.name} di .env.example harus dummy"


def test_find_buildx_uses_docker_cli_plugins(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    plugin = tmp_path / ".docker" / "cli-plugins" / "docker-buildx"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("")
    assert config.find_buildx() == str(plugin)
    assert config.find_buildx("/opt/buildx") == "/opt/buildx"
