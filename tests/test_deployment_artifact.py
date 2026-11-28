"""Deployment artifact gate (FR-35 / NFR-13 / AC-25).

Offline invariants for the shipped container artifact: they read the
``Dockerfile``, ``.dockerignore``, README and the files that are copied into the
image, and never need a Docker daemon. A real ``docker build`` / ``docker run``
is recorded separately (AC-25) because it may be deferred on hosts without a
daemon.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Key-shaped literals only, including hyphenated modern formats
# (sk-proj-..., sk-ant-..., sk_live_...). Configuration *names* such as
# ``api_key_env: OPENAI_API_KEY`` are not values and must not match.
SECRET_PATTERN = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sk[-_][A-Za-z0-9_-]{16,}|axt_[A-Za-z0-9]{8,})"
)


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def contains_secret(text: str) -> bool:
    return bool(SECRET_PATTERN.search(text))


def dockerfile_instructions() -> list[tuple[str, str]]:
    """``(KEYWORD_UPPER, operand)`` pairs.

    Handles line continuations and treats ``#`` as a comment only at the start
    of a line, so a ``#`` inside a RUN argument is never mistaken for a comment.
    Per the Dockerfile spec, instruction keywords are case-insensitive.
    """
    logical: list[str] = []
    buffer = ""
    for raw in read("Dockerfile").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buffer += line[:-1].strip() + " "
            continue
        logical.append(f"{buffer}{line}".strip())
        buffer = ""
    if buffer.strip():
        logical.append(buffer.strip())

    instructions: list[tuple[str, str]] = []
    for line in logical:
        keyword, _, operand = line.partition(" ")
        instructions.append((keyword.upper(), operand.strip()))
    return instructions


def dockerignore_entries() -> list[str]:
    return [
        line.strip().rstrip("/")
        for line in read(".dockerignore").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_dockerfile_builds_non_root_image_running_the_cli():
    text = read("Dockerfile")
    instructions = dockerfile_instructions()

    froms = [operand for keyword, operand in instructions if keyword == "FROM"]
    assert froms == ["python:3.11-slim-bookworm"], (
        "the artifact is single-stage and must pin python:3.11-slim-bookworm"
    )

    workdirs = [operand for keyword, operand in instructions if keyword == "WORKDIR"]
    assert workdirs == ["/app"], "WORKDIR must be /app for the default CMD path"

    copies = [operand for keyword, operand in instructions if keyword == "COPY"]
    for required in (
        "pyproject.toml README.md ./",
        "safco_agent ./safco_agent",
        "config ./config",
    ):
        assert required in copies, f"Dockerfile must COPY {required!r}"

    runs = [operand for keyword, operand in instructions if keyword == "RUN"]
    assert any("pip install --no-cache-dir ." in run for run in runs), (
        "the package must be installed non-editably with a no-cache pip install"
    )
    assert not any("pip install -e" in run or "--editable" in run for run in runs), (
        "an editable install would weaken image immutability"
    )
    assert any("playwright install --with-deps chromium" in run for run in runs), (
        "Chromium and its system libraries must be installed in the image"
    )

    envs = [operand for keyword, operand in instructions if keyword == "ENV"]
    assert any(
        "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in operand for operand in envs
    ), "the browser path must be readable by the non-root runtime user"

    users = [operand for keyword, operand in instructions if keyword == "USER"]
    assert users == ["10001:10001"], (
        "the runtime user must be the numeric uid/gid 10001 pair"
    )
    assert re.search(r"--uid\s+10001\b", text), "the runtime account must use uid 10001"
    assert re.search(r"--gid\s+10001\b", text), "the runtime account must use gid 10001"

    for run in runs:
        if "chown" not in run:
            continue
        assert re.search(r"chown\b[^\n]*\s/app(?:\s|$)", run) is None, (
            "chown must not hand /app itself to the runtime user"
        )
        assert "/app/data" in run and "/app/runs" in run, (
            "only the volume mount points may be chowned"
        )

    entrypoints = [operand for keyword, operand in instructions if keyword == "ENTRYPOINT"]
    assert entrypoints == ['["python", "-m", "safco_agent"]'], (
        "entrypoint must be `python -m safco_agent`"
    )
    commands = [operand for keyword, operand in instructions if keyword == "CMD"]
    assert commands == ['["crawl", "--config", "config/crawl.yaml"]'], (
        "the default command must run the configured crawl"
    )

    for keyword in ("ENV", "ARG"):
        directives = [operand for kind, operand in instructions if kind == keyword]
        assert not any("API_KEY" in operand.upper() for operand in directives), (
            f"secrets must be injected at run time, never baked into {keyword}"
        )
    assert not contains_secret(text), "Dockerfile must not contain a secret-shaped literal"


def test_build_context_has_no_secret_literals():
    # Self-check the detector so a weaker pattern cannot silently pass later.
    assert contains_secret("token=sk-" + "a" * 16)
    assert contains_secret("sk-proj-" + "a" * 40)
    assert contains_secret("sk-ant-" + "b" * 30)
    assert contains_secret("sk_live_" + "c" * 24)
    assert contains_secret("axt_" + "b" * 16)
    assert not contains_secret("pack size 300/box")
    assert not contains_secret("api_key_env: OPENAI_API_KEY")

    targets: list[Path] = [ROOT / "README.md", ROOT / "pyproject.toml"]
    for base in ("safco_agent", "config"):
        targets.extend(sorted((ROOT / base).rglob("*")))

    offenders: list[str] = []
    for path in targets:
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # binary asset: not a credential carrier in this repo
        if contains_secret(content):
            offenders.append(path.relative_to(ROOT).as_posix())
    assert offenders == [], f"secret-shaped literals baked into the image: {offenders}"


def test_dockerignore_drops_local_state_but_keeps_runtime_inputs():
    entries = dockerignore_entries()
    for required in (
        ".git",
        ".env",
        "**/.env",
        ".mypy_cache",
        "**/.mypy_cache",
        "**/__pycache__",
        ".venv",
        "data",
        "runs",
        "tests",
    ):
        assert required in entries, f".dockerignore must exclude {required!r}"
    for kept in ("safco_agent", "config", "pyproject.toml", "README.md"):
        assert kept not in entries, (
            f".dockerignore must keep {kept!r} in the build context"
        )
    assert "*" not in entries and "**" not in entries, (
        "a bare wildcard entry would drop runtime inputs from the build context"
    )


def test_readme_documents_container_build_run_and_mounts():
    readme = read("README.md")
    for token in (
        "docker build -t safco-agent:0.1.0 .",
        "docker run",
        ":/app/data",
        ":/app/runs",
        "safco-agent:0.1.0 resume --run-id",
        "--reverse-scan --budget 10800",
        "safco-agent:0.1.0 crawl --config config/crawl.yaml --llm",
        "uid 10001",
        "-e OPENAI_API_KEY",
    ):
        assert token in readme, f"README must document {token!r}"
