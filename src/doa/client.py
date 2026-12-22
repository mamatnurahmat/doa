"""Klien HTTP untuk `doa api` (CLI mode klien: DOA_API_URL + DOA_API_TOKEN). Hanya stdlib."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import __version__


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}" if status else message)
        self.status = status
        self.message = message


class ApiClient:
    def __init__(self, base_url: str, token: str, timeout: float = 120) -> None:
        if not base_url.startswith(("https://", "http://")):
            raise ApiError(0, f"DOA_API_URL harus diawali https:// (dapat: {base_url!r})")
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def call(self, method: str, path: str, data: dict | None = None, query: dict | None = None) -> Any:
        url = self.base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        body = json.dumps(data).encode() if data is not None else None
        headers = {"User-Agent": f"doa/{__version__}", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()[:2000]
            try:
                msg = json.loads(raw).get("error") or raw.decode(errors="replace")
            except (ValueError, AttributeError):
                msg = raw.decode(errors="replace").strip()[:200] or e.reason
            raise ApiError(e.code, str(msg)) from None
        except urllib.error.URLError as e:
            raise ApiError(0, f"tidak bisa menghubungi {self.base}: {e.reason}") from None

    def health(self) -> dict:
        return self.call("GET", "/healthz")

    def start_build(self, payload: dict) -> dict:
        return self.call("POST", "/v1/builds", payload)

    def status(self, workflow_id: str) -> dict:
        kind = ("scans" if workflow_id.startswith("scan-") else
                "gitops" if workflow_id.startswith("gitops-") else
                "pipelines" if workflow_id.startswith("pipe-") else "builds")
        return self.call("GET", f"/v1/{kind}/{urllib.parse.quote(workflow_id, safe='')}")

    def start_scan(self, payload: dict) -> dict:
        return self.call("POST", "/v1/scans", payload)

    def list_scans(self, limit: int = 10) -> list[dict]:
        return self.call("GET", "/v1/scans", query={"limit": limit})

    def list(self, limit: int = 10) -> list[dict]:
        return self.call("GET", "/v1/builds", query={"limit": limit})

    def gitops_route(self, repo: str, ref: str) -> dict:
        return self.call("GET", "/v1/gitops/routes", query={"repo": repo, "ref": ref})

    def gitops_start(self, repo: str, ref: str, tag: str = "", allow_downgrade: bool = False,
                     requested_by: str = "") -> dict:
        return self.call("POST", "/v1/gitops", {"repo": repo, "ref": ref, "tag": tag, "dry_run": False,
                                                "allow_downgrade": allow_downgrade, "requested_by": requested_by})

    def gitops_plan(self, repo: str, ref: str, tag: str = "", allow_downgrade: bool = False) -> dict:
        return self.call("POST", "/v1/gitops", {"repo": repo, "ref": ref, "tag": tag, "dry_run": True,
                                                "allow_downgrade": allow_downgrade})

    def quota(self, days: int = 7) -> dict:
        return self.call("GET", "/v1/quota", query={"days": days})

    def start_pipeline(self, payload: dict) -> dict:
        return self.call("POST", "/v1/pipelines", payload)

    def list_pipelines(self, limit: int = 10, repo: str = "") -> list[dict]:
        return self.call("GET", "/v1/pipelines", query={"limit": limit, **({"repo": repo} if repo else {})})

    def retry_pipeline(self, workflow_id: str, requested_by: str = "") -> dict:
        return self.call("POST", f"/v1/pipelines/{urllib.parse.quote(workflow_id, safe='')}/retry",
                         {"requested_by": requested_by})

    def cancel_pipeline(self, workflow_id: str) -> dict:
        return self.call("POST", f"/v1/pipelines/{urllib.parse.quote(workflow_id, safe='')}/cancel", {})
