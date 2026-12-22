import pytest

from doa import config


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Setiap test memakai DOA_HOME sementara dan environment bersih dari key doa."""
    monkeypatch.setenv("DOA_HOME", str(tmp_path / "doa-home"))
    monkeypatch.delenv("DOA_ENV_FILE", raising=False)
    for k in config.KEY_NAMES:
        monkeypatch.delenv(k, raising=False)
    config.set_overrides([])
    yield
    config.set_overrides([])


@pytest.fixture(autouse=True)
def dockerfiles(monkeypatch):
    """Tanpa jaringan: Dockerfile repo dibaca dari dict ini (default: tidak ada → pre-flight dilewati)."""
    from doa import remote

    files: dict[str, str] = {}
    monkeypatch.setattr(remote, "read_text", lambda full, ref, path: files.get(path))
    return files
