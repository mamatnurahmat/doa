from doa import safety

LEGACY = """FROM golang:1.24-alpine as builder
ARG BRANCH
ARG PROJECT
ARG GITHUB_USER
ARG GITHUB_TOKEN
ENV GOPRIVATE="github.com/acme-org/*"
RUN echo "machine github.com login ${GITHUB_USER} password ${GITHUB_TOKEN}" > ~/.netrc
RUN go mod download
FROM alpine:latest
ARG BRANCH
COPY --from=builder /go/bin/app .
"""

SECRET_MOUNT = """FROM golang:1.24-alpine as builder
ARG BRANCH
RUN --mount=type=secret,id=github_user,required=true \\
    --mount=type=secret,id=github_token,required=true \\
    printf 'machine github.com login %s password %s\\n' \\
      "$(cat /run/secrets/github_user)" "$(cat /run/secrets/github_token)" > ~/.netrc
FROM alpine:latest
"""


def test_credential_names():
    for name in ("GITHUB_TOKEN", "GIT_AUTH_TOKEN", "GITUSERTOKEN", "BITBUCKET_TOKEN", "DB_PASSWORD", "API_KEY",
                 "AWS_SECRET_ACCESS_KEY", "GITHUB_USER", "BITBUCKET_USER", "NPM_AUTH", "PASS"):
        assert safety.is_credential_name(name), name
    for name in ("BRANCH", "PORT", "PORT2", "PROJECT", "NODE_ENV", "USER_SERVICE_URL", "BYPASS_CACHE", "AUTHOR"):
        assert not safety.is_credential_name(name), name
    assert safety.credential_build_args(["BRANCH=dev", "GITHUB_TOKEN=x", "NPM_TOKEN"]) == ["GITHUB_TOKEN", "NPM_TOKEN"]


def test_scan_legacy_dockerfile_is_blocked():
    scan = safety.scan_dockerfile(LEGACY)
    assert scan.cred_args == ["GITHUB_USER", "GITHUB_TOKEN"] and scan.used == ["GITHUB_USER", "GITHUB_TOKEN"]
    assert not scan.secret_mount and scan.blocked
    assert "BuildKit secret" in scan.summary() and len(scan.summary()) < 300


def test_scan_secret_mount_dockerfile_is_clean():
    scan = safety.scan_dockerfile(SECRET_MOUNT)
    assert scan.cred_args == [] and scan.secret_mount and not scan.blocked


def test_scan_unused_or_mixed_args_only_warn():
    unused = safety.scan_dockerfile("FROM alpine\narg GITHUB_TOKEN=\nRUN echo hi\n")
    assert unused.cred_args == ["GITHUB_TOKEN"] and unused.used == [] and not unused.blocked
    mixed = safety.scan_dockerfile(LEGACY.replace("RUN go mod download",
                                                  "RUN --mount=type=secret,id=github_token go mod download"))
    assert mixed.used and mixed.secret_mount and not mixed.blocked
    assert safety.scan_dockerfile("FROM alpine\nARG GITHUB_TOKEN_FILE\nRUN cat $GITHUB_TOKEN_FILE\n").blocked


def test_image_checks():
    prov_max = '{"linux/amd64":{"SLSA":{"invocation":{"parameters":{"args":{"build-arg:GITHUB_TOKEN":"x",' \
               '"build-arg:BRANCH":"dev"}}},"metadata":{"https://mobyproject.org/buildkit@v1#metadata":{"layers":{}}}}}}'
    assert safety.provenance_mode(prov_max) == "max"
    assert safety.provenance_credential_args(prov_max) == ["GITHUB_TOKEN"]
    prov_min = '{"SLSA":{"invocation":{"parameters":{"args":{"no-cache":""}}}}}'
    assert safety.provenance_mode(prov_min) == "min" and safety.provenance_credential_args(prov_min) == []
    assert safety.provenance_mode("") == "none"
    blobs = {"history": '{"created_by":"RUN |1 T=ghp_dummy_value_123 /bin/sh"}', "provenance": prov_min}
    assert safety.leaked_in(blobs, ["ghp_dummy_value_123", ""]) == ["history"]
    assert safety.leaked_in(blobs, ["short"]) == []
