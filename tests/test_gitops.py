import asyncio
import json

import pytest

from doa import config, gitops
from doa.api import App, Ops, parse_tokens

TOKEN = "tok-0123456789abcdef"

ROWS = [
    {"src_repo": "svc-api", "src_ref": "develop", "dest_gitops_repo": "gitops-a", "dest_gitops_branch": "develop",
     "dest_yaml_path": "cce/develop-a/svc-api_deployment.yaml", "dest_namespace": "develop-a", "dest_infra": "cce",
     "env": "develop", "update_mode": "direct", "enabled": True},
    {"src_repo": "svc-api", "src_ref": "vX.Y.Z", "dest_gitops_repo": "gitops-a", "dest_gitops_branch": "main",
     "dest_yaml_path": "cce/production-b/svc-api_deployment.yaml", "dest_namespace": "production-b",
     "dest_infra": "cce", "env": "production", "update_mode": "pr", "enabled": True, "repo_matched": False},
    {"src_repo": "svc-api", "src_ref": "vX.Y.Z", "dest_gitops_repo": "gitops-a", "dest_gitops_branch": "main",
     "dest_yaml_path": "cce/production-a/svc-api_deployment.yaml", "dest_namespace": "production-a",
     "dest_infra": "cce", "env": "production", "update_mode": "pr", "enabled": True, "repo_matched": True},
    {"src_repo": "svc-api", "src_ref": "vX.Y.Z-sls", "dest_gitops_repo": "gitops-a", "dest_gitops_branch": "main",
     "dest_yaml_path": "k8s/production-a/svc-api_deployment.yaml", "dest_namespace": "production-a",
     "dest_infra": "k8s", "env": "production", "update_mode": "direct", "enabled": True},
    {"src_repo": "svc-old", "src_ref": "staging", "dest_gitops_repo": "gitops-dead", "dest_gitops_branch": "staging",
     "dest_yaml_path": "cce/staging-a/svc-old_deployment.yaml", "update_mode": "direct", "enabled": True},
]

DEPLOY = """apiVersion: apps/v1
kind: Deployment
spec:
  template:
    spec:
      containers:
        - name: app
          image: acme/svc-api:v1.2.3
        - name: sidecar
          image: acme/svc-api-proxy:v9.9.9
"""

KUSTOMIZE = """images:
  - name: acme/svc-api
    newName: acme/svc-api
    newTag: "v1.2.3"
"""


def _store(rows=ROWS):
    pages = {1: rows[:3], 2: rows[3:]}

    def fetch(url):
        page = int(url.split("page=")[1].split("&")[0])
        assert "filter=enabled%3Dtrue" in url and "/api/collections/gitops_map/records" in url
        return json.dumps({"items": pages[page], "totalPages": 2}).encode()

    return gitops.MapStore("http://pb.local", "gitops_map", 60, fetch=fetch)


def _settings(**kw):
    config.set_overrides(["GITHUB_ORG=acme-org", "DOCKERHUB_ORG=acme", "GITOPS_MAP_URL=http://pb.local",
                          "GITOPS_DEAD_REPOS=gitops-dead", *[f"{k}={v}" for k, v in kw.items()]])
    return config.settings()


def test_normalize_ref_matches_legacy_keys():
    assert gitops.normalize_ref("development") == "develop"
    assert gitops.normalize_ref("Develop") == "develop"
    assert gitops.normalize_ref("sandbox") == "sandbox"
    assert gitops.normalize_ref("staging") == "staging"
    assert gitops.normalize_ref("v1.2.3") == "vX.Y.Z"
    assert gitops.normalize_ref("v1.2.3-sls") == "vX.Y.Z-sls"
    assert gitops.normalize_ref("main") is None and gitops.normalize_ref("feature/x") is None


def test_lookup_pages_prefers_repo_matched_and_forces_pr_on_main():
    st = _store()
    t = st.lookup("svc-api", "v2.0.0")
    assert t.path == "cce/production-a/svc-api_deployment.yaml" and t.candidates == 2 and t.mode == "pr"
    sls = st.lookup("svc-api", "v2.0.0-sls")
    assert sls.infra == "k8s" and sls.mode == "pr"            # update_mode direct, tetapi branch main → PR
    dev = st.lookup("svc-api", "development")
    assert dev.mode == "direct" and dev.branch == "develop" and dev.source == "pb:gitops_map"
    assert st.lookup("svc-api", "staging") is None and st.lookup("svc-api", "main") is None
    assert st.status()["rows"] == 5


def test_store_keeps_stale_rows_when_refresh_fails():
    calls = {"n": 0}

    def fetch(_url):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("pb down")
        return json.dumps({"items": ROWS, "totalPages": 1}).encode()

    st = gitops.MapStore("http://pb.local", "gitops_map", 0, fetch=fetch)
    assert st.lookup("svc-api", "develop") is not None
    assert st.lookup("svc-api", "develop") is not None        # TTL 0 → fetch gagal → stale tetap dipakai
    assert "pb down" in st.status()["last_error"]


def test_store_without_url_or_first_load_failure_raises():
    with pytest.raises(config.ConfigError):
        gitops.MapStore("", "gitops_map").lookup("svc-api", "develop")

    def boom(_u):
        raise OSError("pb down")

    with pytest.raises(OSError):
        gitops.MapStore("http://pb.local", "gitops_map", fetch=boom).lookup("svc-api", "develop")


def test_apply_update_deployment_only_touches_target_image():
    assert gitops.current_tags(DEPLOY, "acme/svc-api") == ["v1.2.3"]
    new, ok = gitops.apply_update(DEPLOY, "acme/svc-api", "v1.3.0")
    assert ok and "image: acme/svc-api:v1.3.0" in new and "acme/svc-api-proxy:v9.9.9" in new
    same, ok2 = gitops.apply_update(DEPLOY, "acme/svc-api", "v1.2.3")
    assert ok2 and same == DEPLOY
    _, none = gitops.apply_update(DEPLOY, "acme/other", "v1")
    assert not none


def test_apply_update_kustomize_new_tag():
    assert gitops.current_tags(KUSTOMIZE, "acme/svc-api") == ["v1.2.3"]
    new, ok = gitops.apply_update(KUSTOMIZE, "acme/svc-api", "v2.0.0")
    assert ok and 'newTag: "v2.0.0"' in new


def test_pr_head_regex_has_token_boundary():
    r = gitops.pr_head_re("acme/svc-api", "v2.5.4")
    assert r.search("gitops/update-svc-api-v2.5.4-cce-ab12")
    assert r.search("release/update-svc-api-v2.5.4")
    assert not r.search("gitops/update-svc-api-v2.5.40-cce-ab12")


def _plan(content=DEPLOY, ref="v1.3.0", image="acme/svc-api:v1.3.0", hub=True, pr=None, repo="svc-api"):
    reads = []

    def read(full, branch, path):
        reads.append((full, branch, path))
        return content

    p = gitops.plan(_settings(), repo, ref, image, store=_store(), read=read,
                    hub=lambda _i: {"digest": "sha256:x"} if hub else None,
                    open_pr=lambda *a: pr)
    return p, reads


def test_plan_would_pr_with_diff_reads_gitops_org():
    p, reads = _plan()
    assert p.status == "would-pr" and p.current == ["v1.2.3"] and p.image_ready is True
    assert reads == [("acme-org/gitops-a", "main", "cce/production-a/svc-api_deployment.yaml")]
    assert "-          image: acme/svc-api:v1.2.3" in p.diff and "+          image: acme/svc-api:v1.3.0" in p.diff
    assert p.file_url.endswith("/acme-org/gitops-a/blob/main/cce/production-a/svc-api_deployment.yaml")


def test_plan_statuses():
    assert _plan(ref="develop", image="acme/svc-api:abc1234")[0].status == "would-push"
    assert _plan(image="acme/svc-api:v1.2.3", ref="v1.2.3")[0].status == "no-change"
    assert _plan(hub=False)[0].status == "image-missing"
    assert _plan(content="kind: Deployment\n")[0].status == "no-match"
    assert _plan(content=None)[0].status == "not-found"
    assert _plan(ref="main", image="acme/svc-api:abc1234")[0].status == "no-route"
    assert _plan(repo="svc-old", ref="staging", image="acme/svc-old:abc1234")[0].status == "dead-repo"
    found = {"number": 7, "url": "https://x/pull/7", "title": "t"}
    p = _plan(pr=found)[0]
    assert p.status == "pr-exists" and p.open_pr == found


def test_find_open_pr_checks_head_and_file():
    pulls = [{"number": 1, "head": {"ref": "gitops/update-svc-api-v1.3.0-x"}, "html_url": "u1", "title": "a"},
             {"number": 2, "head": {"ref": "gitops/update-svc-api-v1.3.0-y"}, "html_url": "u2", "title": "b"},
             {"number": 3, "head": {"ref": "gitops/update-svc-api-v1.3.01-z"}, "html_url": "u3", "title": "c"}]
    files = {1: [{"filename": "other.yaml"}], 2: [{"filename": "cce/p/svc-api_deployment.yaml"}]}

    def gh(path):
        if path.endswith("/pulls?state=open&per_page=100"):
            return pulls
        return files[int(path.split("/pulls/")[1].split("/")[0])]

    assert gitops.find_open_pr("o/gitops-a", "cce/p/svc-api_deployment.yaml", "acme/svc-api", "v1.3.0", gh) == \
        {"number": 2, "url": "u2", "title": "b"}


# ───────────────────────── API ─────────────────────────
def _app(calls):
    async def route(repo, ref):
        calls.append(("route", repo, ref))
        return {"repo": repo, "ref": ref, "target": None}

    async def plan(repo, ref, tag, downgrade):
        calls.append(("plan", repo, ref, tag, downgrade))
        return {"status": "would-pr"}

    async def nop(*_a):
        return {}

    return App(Ops(nop, nop, nop, nop, gitops_route=route,
                   gitops_plan=lambda r, f, t, dg: plan(gitops.validate(r, f, t) or r, f, t, dg)),
               asyncio.run, parse_tokens(f"alice:{TOKEN}"), ("cloud",), "acme-org", "linux/amd64")


def test_api_gitops_routes_and_dry_run_only():
    calls = []
    app = _app(calls)
    auth = f"Bearer {TOKEN}"
    assert app.handle("GET", "/v1/gitops/routes", {"repo": ["svc-api"], "ref": ["v1.0.0"]}, b"", "")[0] == 401
    code, body = app.handle("GET", "/v1/gitops/routes", {"repo": ["svc-api"], "ref": ["v1.0.0"]}, b"", auth)
    assert code == 200 and calls[-1] == ("route", "svc-api", "v1.0.0")
    code, _ = app.handle("POST", "/v1/gitops", {}, json.dumps({"repo": "svc-api", "ref": "v1.0.0"}).encode(), auth)
    assert code == 501
    code, body = app.handle("POST", "/v1/gitops", {},
                            json.dumps({"repo": "svc-api", "ref": "v1.0.0", "dry_run": True}).encode(), auth)
    assert code == 200 and body["status"] == "would-pr" and calls[-1] == ("plan", "svc-api", "v1.0.0", "", False)
    code, body = app.handle("POST", "/v1/gitops", {},
                            json.dumps({"repo": "../x", "ref": "v1", "dry_run": True}).encode(), auth)
    assert code == 400 and "repo" in body["error"]


def test_downgrade_guard():
    assert gitops.is_downgrade(["v1.0.6-sls"], "v1.0.5-sls") == "v1.0.6-sls"
    assert gitops.is_downgrade(["v1.0.6-sls"], "v1.0.7-sls") == ""
    assert gitops.is_downgrade(["v1.10.0"], "v1.9.9") == "v1.10.0"          # numerik, bukan leksikal
    assert gitops.is_downgrade(["v2.0.0"], "v1.0.0-sls") == ""              # akhiran beda → tidak dibandingkan
    assert gitops.is_downgrade(["abc1234"], "def5678") == ""
    p = gitops.plan(_settings(), "svc-api", "v1.0.0", "acme/svc-api:v1.0.0", store=_store(),
                    read=lambda *a: DEPLOY, hub=lambda _i: {}, open_pr=lambda *a: None)
    assert p.status == "downgrade" and "v1.2.3" in p.message and p.diff
    p = gitops.plan(_settings(), "svc-api", "v1.0.0", "acme/svc-api:v1.0.0", store=_store(),
                    read=lambda *a: DEPLOY, hub=lambda _i: {}, open_pr=lambda *a: None, allow_downgrade=True)
    assert p.status == "would-pr"


def test_plan_without_registry_credentials():
    def hub(_image):
        raise gitops.ConfigError("DOCKERHUB_USER kosong")
    p = gitops.plan(_settings(), "svc-api", "v1.3.0", "acme/svc-api:v1.3.0", store=_store(),
                    read=lambda *a: DEPLOY, hub=hub, open_pr=lambda *a: None)
    assert p.status == "would-pr" and p.image_ready is None
    assert p.warnings == ["image tidak dicek: kredensial registry tidak tersedia di server ini"]
