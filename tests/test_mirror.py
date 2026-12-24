"""Catatan status pipeline ke PocketBase (mirror.py): pemetaan field + upsert tanpa jaringan."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from doa import mirror, remote
from doa.config import Settings
from doa.models import MirrorUpdate
from doa.pipeline import initial_stages


def _settings(**kw) -> Settings:
    base = {"temporal_address": "x", "temporal_namespace": "x", "task_queue": "x", "kube_context": "",
            "temporal_k8s_namespace": "", "temporal_k8s_service": "", "github_org": "acme-org", "registry": "acme",
            "cloud_builder": "", "build_mode": "cloud", "local_builder": "", "buildx_bin": "", "git_context": "",
            "platform": "linux/amd64", "build_memory": "", "build_cpu_period": "", "build_cpu_quota": "",
            "netrc": "", "fe_repo_match": (), "log_dir": None, "status_pb_url": "http://pb:8090"}
    base.update(kw)
    return Settings(**base)


def _update(**kw) -> MirrorUpdate:
    stages = initial_stages()
    stages[0].update(status="succeeded", started="2026-12-23T02:31:25.123456+00:00",
                     ended="2026-12-23T02:31:27.623456+00:00", note="acme-org/svc@develop = 0381069",
                     meta={"sha": "0381069", "image_tag": "0381069"})
    stages[1].update(status="running", started="2026-12-23T02:31:27+00:00", workflow_id="build-svc-0381069")
    u = MirrorUpdate(workflow_id="pipe-svc-develop-0381069", repo="svc", ref="develop",
                     sha="0381069ca0739a00b24f11474636e7a8c13ae3d9", status="running", source="relay",
                     requested_by="relay/dev-1", author="dev-1", commit_msg="chore: uji", delivery_id="d-1",
                     started="2026-12-23T02:31:25.000001+00:00", stages=stages[:2])
    return replace(u, **kw)


def test_pb_time_and_fields():
    assert mirror.pb_time("2026-12-23T02:31:25.123456+00:00") == "2026-12-23 02:31:25.123Z"
    assert mirror.pb_time("2026-12-23T09:31:25+07:00") == "2026-12-23 02:31:25.000Z"
    assert mirror.pb_time("") == "" and mirror.pb_time("bukan-tanggal") == ""
    u = _update()
    t = mirror.trigger_fields(u, "2026-12-23 02:32:00.000Z")
    assert t["dedup_key"] == "doa:pipe-svc-develop-0381069" and t["pipelinerun_name"] == u.workflow_id
    assert (t["sha"], t["source"], t["status"], t["author"]) == ("0381069", "webhook", "running", "dev-1")
    assert t["triggered_at"] == "2026-12-23 02:31:25.000Z" and t["updated_at"] == "2026-12-23 02:32:00.000Z"
    c = mirror.trigger_fields(replace(u, status="cancelled", source="manual", author=""), "now")
    assert (c["status"], c["error_message"], c["source"], c["author"]) == ("failed", "dibatalkan", "manual",
                                                                           "relay/dev-1")
    for src, want in (("action", "action"), ("webhook", "webhook"), ("hook", "webhook"), ("retry", "manual"),
                      ("api", "manual")):
        assert mirror.trigger_fields(replace(u, source=src), "now")["source"] == want, src
    s = mirror.stage_fields(u, u.stages[0])
    assert (s["stage"], s["phase"], s["seq"], s["status"], s["source"]) == ("checkout", "ci", 1, "succeeded", "doa")
    assert s["duration_sec"] == 3 and isinstance(s["duration_sec"], int) and s["meta"]["engine"] == "doa" and s["meta"]["image_tag"] == "0381069"
    b = mirror.stage_fields(u, u.stages[1])
    assert b["steps"] == "build-svc-0381069" and b["meta"]["workflow_id"] == "build-svc-0381069"
    assert b["finished_at"] == "" and b["duration_sec"] == 0
    x = mirror.stage_fields(u, {**u.stages[1], "status": "cancelled", "note": ""})
    assert x["status"] == "failed" and x["message"] == "dibatalkan" and x["meta"]["cancelled"] is True


class FakePB:
    """Server PocketBase tiruan: menyimpan record per collection, mencatat setiap panggilan."""

    def __init__(self, fail: int = 0, auth: bool = False) -> None:
        self.rows: dict[str, dict[str, dict]] = {"pipeline_trigger": {}, "pipeline_stage": {}}
        self.calls: list[tuple[str, str]] = []
        self.fail = fail
        self.auth = auth
        self.n = 0

    def __call__(self, url, *, headers=None, data=None, method=None, timeout=30):
        method = method or "GET"
        path = url.split("http://pb:8090", 1)[1]
        self.calls.append((method, path.split("?")[0]))
        if self.fail:
            raise remote.HttpError(self.fail, "rusak")
        if path.endswith("/auth-with-password"):
            assert data == {"identity": "bot@x", "password": "rahasia"}
            return json.dumps({"token": "TKN"}).encode()
        if self.auth:
            assert (headers or {}).get("Authorization") == "TKN"
        col = path.split("/api/collections/")[1].split("/")[0]
        rows = self.rows[col]
        tail = path.split("/records", 1)[1]
        if method == "GET":
            from urllib.parse import parse_qs, urlparse
            filt = parse_qs(urlparse(url).query)["filter"][0]
            conds = dict(c.split("=", 1) for c in filt.replace(" ", "").split("&&"))
            hit = [r for r in rows.values() if all(str(r.get(k)) == v.strip("'") for k, v in conds.items())]
            return json.dumps({"items": [{"id": r["id"]} for r in hit[:1]]}).encode()
        if method == "POST":
            self.n += 1
            rid = f"r{self.n}"
            rows[rid] = {**data, "id": rid}
            return json.dumps(rows[rid]).encode()
        rid = tail.strip("/")
        if rid not in rows:
            raise remote.HttpError(404, "not found")
        rows[rid].update(data)
        return b"{}"


def test_push_creates_then_patches_by_id():
    pb, s = FakePB(), _settings()
    r = mirror.push(s, _update(), http=pb)
    assert r.ok and r.trigger_id and set(r.stage_ids) == {"checkout", "build"}
    trig = pb.rows["pipeline_trigger"][r.trigger_id]
    assert trig["status"] == "running" and trig["dedup_key"] == "doa:pipe-svc-develop-0381069"
    assert {x["stage"]: x["status"] for x in pb.rows["pipeline_stage"].values()} == \
        {"checkout": "succeeded", "build": "running"}
    pb.calls.clear()
    st = _update().stages[1] | {"status": "skipped", "ended": "2026-12-23T02:31:40+00:00", "note": "cache"}
    r2 = mirror.push(s, _update(status="succeeded", stages=[st], trigger_id=r.trigger_id, stage_ids=r.stage_ids),
                     http=pb)
    assert r2.ok and pb.calls == [("PATCH", f"/api/collections/pipeline_trigger/records/{r.trigger_id}"),
                                  ("PATCH", f"/api/collections/pipeline_stage/records/{r.stage_ids['build']}")]
    assert pb.rows["pipeline_trigger"][r.trigger_id]["status"] == "succeeded"
    assert len(pb.rows["pipeline_stage"]) == 2


def test_push_reuses_existing_records_and_recovers_deleted_id():
    pb, s = FakePB(), _settings()
    first = mirror.push(s, _update(), http=pb)
    # run ulang commit yang sama (id workflow sama, id record belum diketahui) → record lama dipakai lagi
    again = mirror.push(s, _update(), http=pb)
    assert again.trigger_id == first.trigger_id and again.stage_ids == first.stage_ids
    del pb.rows["pipeline_trigger"][first.trigger_id]              # record dihapus dari luar → PATCH 404
    third = mirror.push(s, _update(trigger_id=first.trigger_id), http=pb)
    assert third.ok and third.trigger_id != first.trigger_id and len(pb.rows["pipeline_trigger"]) == 1


def test_push_never_raises_and_auth_is_optional():
    r = mirror.push(_settings(), _update(), http=FakePB(fail=500))
    assert not r.ok and "HTTP 500" in r.error
    assert mirror.push(_settings(status_pb_url=""), _update(), http=FakePB()).error == "STATUS_PB_URL kosong"
    assert mirror.push(_settings(), _update(sha=""), http=FakePB()).error == "sha belum diketahui"
    mirror.AUTH.reset()
    pb = FakePB(auth=True)
    s = _settings(status_pb_identity="bot@x", status_pb_password="rahasia")
    assert mirror.push(s, _update(), http=pb).ok
    assert pb.calls[0] == ("POST", "/api/collections/_superusers/auth-with-password")
    n = sum(1 for c in pb.calls if c[1].endswith("auth-with-password"))
    assert mirror.push(s, _update(), http=pb).ok
    assert sum(1 for c in pb.calls if c[1].endswith("auth-with-password")) == n   # token di-cache
    mirror.AUTH.reset()


@pytest.mark.parametrize("status,expected", [("succeeded", "succeeded"), ("failed", "failed"),
                                             ("cancelled", "failed"), ("running", "running")])
def test_trigger_status_mapping(status, expected):
    assert mirror.trigger_fields(_update(status=status), "now")["status"] == expected
