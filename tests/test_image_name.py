"""Nama image = nama repo (sama dengan pipeline Tekton), bukan `IMAGE` di cicd.json."""
import pytest

from doa import activities, remote
from doa.models import BuildRequest


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setenv("GITHUB_ORG", "example-org")
    monkeypatch.setenv("DOCKERHUB_ORG", "registry-org")
    monkeypatch.setattr(remote, "commit_sha", lambda full, ref: "29b7779abcdef0123456789")
    cicd: dict = {}
    monkeypatch.setattr(remote, "read_cicd", lambda full, ref: (dict(cicd), "cicd.json" if cicd else ""))
    return cicd


@pytest.mark.parametrize("ref, tag", [("develop", "29b7779"), ("v1.2.3", "v1.2.3")])
def test_image_ignores_cicd_image(source, ref, tag):
    source.update({"IMAGE": "other-service-module", "PORT": "1101"})
    src = activities.resolve_source_sync(BuildRequest(repo="svc-be-transaction-module", ref=ref))
    assert src.image == f"registry-org/svc-be-transaction-module:{tag}"
    assert src.cicd["IMAGE"] == "other-service-module"  # tetap tersedia sebagai info


def test_image_without_cicd(source):
    src = activities.resolve_source_sync(BuildRequest(repo="svc-be-config-module", ref="develop"))
    assert src.image == "registry-org/svc-be-config-module:29b7779"
