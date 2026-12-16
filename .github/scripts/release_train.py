# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The OpenJD release train (release_train.yml): one polling run moves a release through
# openjd-rs -> openjd-model -> openjd-sessions -> {openjd-cli, deadline-cloud-worker-agent}.
#
# Every run reads the whole state from GitHub, PyPI and crates.io, so every step is idempotent and nothing is
# stored between runs. A person merges every PR; Slack says what to merge or fix.
#   notify   posts what happened in this run's window W = (S, T]: T is this run's start, S the start of the newest
#            earlier successful run that was not a dry run. Each event has one fixed time, so it is posted once.
#   edge     opens one bump PR per child, on a fresh release-train/bump-<hash> branch, once no parent is settling.
#   5c       dispatches the child's own Release: Bump after its bump PR is merged.
#   kickoff  in the 24 hours after the weekly epoch, dispatches Release: Bump of each repository with something
#            releasable (semantic-release --print-tag), unless a parent or its own bump is still in flight.
# A per-repository error never stops the others: it becomes a run annotation, and a Slack post only when that
# repository was not already failing in the previous run.
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

__all__ = [
    "profile",
    "Train",
    "Gh",
    "Slack",
    "Registry",
    "window",
    "epoch",
    "runner_only",
    "branch_name",
    "model_pins",
    "sessions_pin",
    "cli_pin",
    "wa_pins",
    "find_python",
    "find_cargo",
    "set_pin",
    "main",
]

# -- config -----------------------------------------------------------------------------------------------------

KICKOFF_WEEKDAY: int = 0  # Monday
KICKOFF_HOUR_UTC: int = 15
KICKOFF_TTL: timedelta = timedelta(hours=24)
WINDOW_CAP: timedelta = timedelta(hours=24)
FIRST_WINDOW: timedelta = timedelta(hours=1)
PYPI_LAG: timedelta = timedelta(minutes=15)
WAIT_FOR_RUN_S: float = 60.0
WAIT_POLL_S: float = 5.0

BRANCH_PREFIX: str = "release-train/bump-"
BUMP_WORKFLOW: str = "release_bump.yml"
PUBLISH_WORKFLOW: str = "release_publish.yml"
SELF_WORKFLOW: str = "release_train.yml"
DRY_SUFFIX: str = "(dry run)"
KICKOFF_TITLE: str = "Release train kickoff"
ERROR_TITLE: str = "release-train-error"
CRATES: tuple[str, ...] = ("openjd-expr", "openjd-model", "openjd-sessions")
CARGO_TOML: str = "rust-bindings/Cargo.toml"
PYPROJECT: str = "pyproject.toml"
RUST_FILES: tuple[str, ...] = (CARGO_TOML, "Cargo.lock", "THIRD-PARTY-LICENSES.txt")
RELEASE_PR = re.compile(r"chore\(release\): (\d+\.\d+\.\d+)")
VERSION_TAG = re.compile(r"\d+\.\d+\.\d+")
CRATE_TAG = re.compile(r"(openjd-[a-z-]+)-v(\d+\.\d+\.\d+)")
PRINT_TAG = re.compile(r"v?\d{1,9}\.\d{1,9}\.\d{1,9}(?:-[0-9A-Za-z.-]{1,60})?")
# The Release: Bump step that runs `semantic-release --strict version` (upstream reusable bump; the fork rehearsal
# shim), and what that command prints when it exits 2 because nothing is releasable.
VERSION_STEPS: tuple[str, ...] = ("NextSemver", "Open the release PR")
NO_RELEASE = re.compile(r"No release will be made, \S+ has already been released!")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
CARGO_ABOUT: str = "0.9.3"
# A Release: Bump or Release: Publish run that ended like this is posted (unless the Bump released nothing).
RUN_ENDS: dict[str, str] = {
    "failure": "failed",
    "cancelled": "was cancelled",
    "timed_out": "timed out",
    "startup_failure": "failed to start",
}
CLOSED_PAGES: int = 5  # closed PRs are read newest update first, at most this many pages of 100
TOKEN = "RELEASE_TRAIN_TOKEN"
TOKEN_AWS_DEADLINE = "RELEASE_TRAIN_TOKEN_AWS_DEADLINE"
ORDER: tuple[str, ...] = ("rs", "model", "sessions", "cli", "wa")


@dataclass(frozen=True)
class Repo:
    key: str
    owner: str
    name: str
    branch: str
    package: str
    parents: tuple[str, ...]
    ci: tuple[str, ...]  # PR CI workflows whose failure on a bump PR is posted
    token_env: str

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Profile:
    name: str
    repos: dict[str, Repo]
    # Whether a GitHub prerelease counts as a release (the fork's rehearsal releases).
    prereleases: bool
    registry_gate: bool  # whether a Python parent must be on PyPI before a child bumps to it


def profile(name: str, fork_owner: str = "") -> Profile:
    """The upstream organizations, or `fork_owner`'s forks of every repository, on their rt-ci branches (a
    rehearsal: releases there are GitHub prereleases, never on PyPI or crates.io)."""
    if name not in ("upstream", "fork") or (name == "fork" and not fork_owner):
        raise ValueError(f"unknown profile {name!r} (a fork profile needs its owner)")
    fork: bool = name == "fork"
    ojd: str = fork_owner if fork else "OpenJobDescription"
    awsd: str = fork_owner if fork else "aws-deadline"
    main: str = "rt-ci" if fork else "mainline"
    repos: dict[str, Repo] = {
        "rs": Repo(
            "rs", ojd, "openjd-rs", "rt-ci" if fork else "main", "openjd-rs", (), (), "GITHUB_TOKEN"
        ),
        "model": Repo(
            "model",
            ojd,
            "openjd-model-for-python",
            main,
            "openjd-model",
            ("rs",),
            ("Code Quality", "Rust Quality"),
            TOKEN,
        ),
        "sessions": Repo(
            "sessions",
            ojd,
            "openjd-sessions-for-python",
            main,
            "openjd-sessions",
            ("model",),
            ("Code Quality",),
            TOKEN,
        ),
        "cli": Repo(
            "cli",
            ojd,
            "openjd-cli",
            main,
            "openjd-cli",
            ("sessions", "model"),
            ("Code Quality",),
            TOKEN,
        ),
        "wa": Repo(
            "wa",
            awsd,
            "deadline-cloud-worker-agent",
            main,
            "deadline-cloud-worker-agent",
            ("sessions",),
            ("Code Quality",),
            TOKEN_AWS_DEADLINE,
        ),
    }
    return Profile(name, repos, prereleases=fork, registry_gate=not fork)


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# -- gh: GitHub REST and the registries -------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


Opener = Callable[..., Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # Http follows a redirect itself, so the token never goes to another host


class Http:
    """JSON (or text) over HTTPS. A GET is retried 3 times on a 5xx, 429 or connection error; a write is sent
    once, because a write answered with an error may still have landed (a second dispatch would start a second
    Release: Bump). A GET follows a redirect, without the headers when it leaves the host (a job log is served
    from a signed storage URL)."""

    def __init__(
        self,
        opener: Opener = urllib.request.build_opener(_NoRedirect()).open,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.opener = opener
        self.sleep = sleep

    def call(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: Any = None,
        raw: bool = False,
        hops: int = 0,
    ) -> Any:
        data: bytes | None = json.dumps(body).encode() if body is not None else None
        shown: str = f"{method} {urllib.parse.urlsplit(url).path}"
        attempts: int = 3 if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(
                url,
                data=data,
                method=method,
                headers={"User-Agent": "openjd-release-train", **headers},
            )
            try:
                with self.opener(req, timeout=30) as resp:
                    text: str = resp.read().decode("utf-8", "replace")
                if raw:
                    return text
                return json.loads(text) if text.strip() else None
            except urllib.error.HTTPError as e:
                location: str | None = e.headers.get("Location") if e.headers else None
                if (
                    e.code in (301, 302, 303, 307, 308)
                    and location
                    and method == "GET"
                    and hops < 3
                ):
                    nxt: str = urllib.parse.urljoin(url, location)
                    same: bool = (
                        urllib.parse.urlsplit(nxt).netloc == urllib.parse.urlsplit(url).netloc
                    )
                    return self.call("GET", nxt, headers if same else {}, raw=raw, hops=hops + 1)
                if (e.code < 500 and e.code != 429) or attempt == attempts:
                    raise ApiError(e.code, f"{shown}: HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt == attempts:
                    raise ApiError(0, f"{shown}: {type(e).__name__}") from None
            self.sleep(2.0 * attempt)
        raise AssertionError("unreachable")


class Gh:
    """The GitHub REST API with one token."""

    def __init__(self, token: str, http: Http, base: str = "https://api.github.com") -> None:
        self._headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._http = http
        self._base = base

    def request(self, method: str, path: str, body: Any = None) -> Any:
        return self._http.call(method, f"{self._base}{path}", self._headers, body)

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def text(self, path: str) -> str:
        return str(self._http.call("GET", f"{self._base}{path}", self._headers, raw=True))


class Registry:
    """crates.io and PyPI, read anonymously."""

    def __init__(self, http: Http) -> None:
        self._http = http

    def newest_crate(self, crate: str) -> tuple[str, datetime]:
        doc: Any = self._http.call(
            "GET", f"https://crates.io/api/v1/crates/{crate}", {"Accept": "application/json"}
        )
        version: str = str(doc["crate"]["max_stable_version"])
        made: list[str] = [
            str(v["created_at"]) for v in doc.get("versions") or [] if v.get("num") == version
        ]
        return version, parse_time(made[0]) if made else datetime.now(timezone.utc)

    def pypi_upload(self, package: str, version: str) -> datetime | None:
        """The earliest upload time of `package` `version` on PyPI, None while PyPI does not serve it."""
        try:
            doc: Any = self._http.call(
                "GET",
                f"https://pypi.org/pypi/{package}/{version}/json",
                {"Accept": "application/json"},
            )
        except ApiError as e:
            if e.status == 404:
                return None
            raise
        times: list[datetime] = [
            parse_time(str(u["upload_time_iso_8601"])) for u in doc.get("urls") or []
        ]
        return min(times) if times else None


# -- pins: located by requirement name, rewritten in place ------------------------------------------------------

_CLAUSE = re.compile(r"(===|==|~=|!=|<=|>=|<|>)(\s*)([^\s,;]+)")
_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?")


@dataclass(frozen=True)
class Pin:
    name: str
    spec: str
    start: int  # span of `spec` in the file text
    end: int


def _section(text: str, header: str) -> tuple[int, int] | None:
    match = re.search(r"^\[" + re.escape(header) + r"\][ \t]*\r?$", text, re.MULTILINE)
    if match is None:
        return None
    following = re.compile(r"^\[", re.MULTILINE).search(text, match.end())
    return match.end(), following.start() if following else len(text)


def find_python(text: str, name: str) -> Pin | None:
    """`name`'s requirement in pyproject.toml's [project] dependencies (comments in the array are skipped)."""
    section = _section(text, "project")
    array = (
        re.compile(r"^dependencies\s*=\s*\[", re.MULTILINE).search(text, *section)
        if section
        else None
    )
    if array is None:
        return None
    i: int = array.end()
    while i < len(text) and text[i] != "]":
        if text[i] == "#":
            i = text.find("\n", i) % (len(text) + 1)
        elif text[i] in "\"'":
            close: int = text.find(text[i], i + 1)
            req = _REQUIREMENT.match(text, i + 1, close)
            if req is not None and canonicalize_name(req.group(1)) == canonicalize_name(name):
                marker: int = text.find(";", req.end(), close)
                raw: str = text[req.end() : marker if marker >= 0 else close]
                start: int = req.end() + len(raw) - len(raw.lstrip())
                return Pin(name, raw.strip(), start, start + len(raw.strip()))
            i = close
        i += 1
    return None


def find_cargo(text: str, crate: str) -> Pin | None:
    """A `crate = "x.y.z"` line in Cargo.toml's [dependencies] (caret semantics)."""
    section = _section(text, "dependencies")
    if section is None:
        return None
    match = re.compile(r"^" + re.escape(crate) + r'[ \t]*=[ \t]*"([^"]*)"', re.MULTILINE).search(
        text, *section
    )
    return Pin(crate, match.group(1), match.start(1), match.end(1)) if match else None


def set_pin(text: str, pin: Pin, spec: str) -> str:
    return text[: pin.start] + spec + text[pin.end :]


def _replace(spec: str, op: str, value: str) -> str:
    """`spec` with the version of its `op` clause replaced; nothing else changes."""
    for clause in _CLAUSE.finditer(spec):
        if clause.group(1) == op:
            return spec[: clause.start(3)] + value + spec[clause.end(3) :]
    raise ValueError(f"{spec!r} has no {op} clause")


def _bound(spec: str, op: str) -> Version:
    for clause in _CLAUSE.finditer(spec):
        if clause.group(1) == op:
            return Version(clause.group(3))
    raise ValueError(f"{spec!r} has no {op} clause")


def model_pins(current: dict[str, str], newest: dict[str, str]) -> dict[str, str]:
    """The bindings' crate requirements: each moves to the newest crates.io release, a patch included."""
    return {
        c: newest[c] if c in newest and Version(newest[c]) > Version(spec) else spec
        for c, spec in current.items()
    }


def sessions_pin(spec: str, newest: str) -> str:
    """`>= A.B,< A.B+1`: on a newer openjd-model minor, both bounds move to it."""
    n: Version = Version(newest)
    floor: Version = _bound(spec, ">=")
    if (n.major, n.minor) <= (floor.major, floor.minor):
        return spec
    return _replace(_replace(spec, ">=", f"{n.major}.{n.minor}"), "<", f"{n.major}.{n.minor + 1}")


def cli_pin(spec: str, newest: str) -> str:
    """Only the upper bound moves, to `< newest.minor + 1`, once it excludes the newest release."""
    n: Version = Version(newest)
    if n < _bound(spec, "<"):
        return spec
    return _replace(spec, "<", f"{n.major}.{n.minor + 1}")


def wa_pins(
    sessions_spec: str, model_spec: str, newest_sessions: str, model_at_tag: str
) -> tuple[str, str]:
    """`openjd-sessions == X.Y.Z` on any newer sessions release; the openjd-model range is the one sessions X.Y.Z
    itself requires (kept as written when the two ranges are equal)."""
    pinned: Version = _bound(sessions_spec, "==")
    sessions: str = (
        _replace(sessions_spec, "==", newest_sessions)
        if Version(newest_sessions) > pinned
        else sessions_spec
    )
    model: str = (
        model_spec if SpecifierSet(model_spec) == SpecifierSet(model_at_tag) else model_at_tag
    )
    return sessions, model


def branch_name(targets: dict[str, str]) -> str:
    text: str = "\n".join(sorted(f"{name}={req}" for name, req in targets.items()))
    return BRANCH_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:8]


# -- notify: neutral Slack posts --------------------------------------------------------------------------------

EMOJI: dict[str, str] = {
    "bump_pr_opened": "\u2b06\ufe0f",
    "bump_ci_failed": "\U0001f6e0\ufe0f",
    "release_pr_opened": "\U0001f4e6",
    "released": "\U0001f680",
    "new_model_on_pypi": "\U0001f4e5",
    "workflow_error": "\U0001f6a8",
    "kickoff_idle": "\U0001f4a4",
}
ACTION_EVENTS: frozenset[str] = frozenset({"bump_ci_failed", "new_model_on_pypi"})
_REJECTED = re.compile(r"not sent: HTTP 4\d\d\b")


class Slack:
    """Posts {event,title,repo,version,status,reason,link,action} to a Slack Workflow webhook. Action events go to
    the action webhook; one it rejects with a 4xx goes to the default webhook (a timeout or 5xx may follow a
    delivered post, so it is not repeated). Never raises, and never prints a webhook URL."""

    def __init__(
        self,
        default: str,
        action: str,
        fork: bool,
        dry_run: bool,
        opener: Opener = urllib.request.urlopen,
    ) -> None:
        self._default = default.strip()
        self._action = action.strip()
        self._fork = fork
        self._dry = dry_run
        self._opener = opener
        self.sent: list[dict[str, str]] = []

    def payload(
        self,
        event: str,
        repo: str,
        title: str,
        version: str = "",
        status: str = "",
        reason: str = "",
        link: str = "",
        action: str = "",
    ) -> dict[str, str]:
        title = f"{EMOJI[event]} {title}"
        return {
            "event": event,
            "title": f"[fork test] {title}" if self._fork else title,
            "repo": repo,
            "version": version,
            "status": status,
            "reason": reason,
            "link": link,
            "action": action,
        }

    def _send(self, url: str, body: dict[str, str]) -> str:
        if not url.startswith("https://"):
            return "not sent: no https webhook is configured"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with self._opener(req, timeout=10) as resp:
                status: int = int(getattr(resp, "status", 0) or 0)
        except urllib.error.HTTPError as e:
            return f"not sent: HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 - a post never fails the run
            return f"not sent: {type(e).__name__}"
        return f"sent (HTTP {status})" if 200 <= status < 300 else f"not sent: HTTP {status}"

    def post(self, body: dict[str, str]) -> str:
        self.sent.append(body)
        if self._dry:
            outcome: str = f"dry run, not sent: {json.dumps(body, ensure_ascii=False)}"
        else:
            url: str = (
                self._action if body["event"] in ACTION_EVENTS and self._action else self._default
            )
            outcome = self._send(url, body)
            if _REJECTED.match(outcome) and url != self._default and self._default:
                outcome += f"; default webhook: {self._send(self._default, body)}"
        print(f"Slack {body['event']} ({body['repo']}): {outcome}")
        return outcome


# -- poll -------------------------------------------------------------------------------------------------------


def window(
    runs: list[dict[str, Any]], current_id: int, now: datetime
) -> tuple[datetime, int | None]:
    """S of W = (S, T]: the start of the newest earlier successful run that was not a dry run (capped at T-24h;
    T-1h when there is none), and that run's id."""
    done: list[dict[str, Any]] = [
        r
        for r in runs
        if int(r["id"]) != current_id
        and r.get("conclusion") == "success"
        and not str(r.get("display_title", "")).endswith(DRY_SUFFIX)
        and parse_time(str(r["run_started_at"])) < now
    ]
    if not done:
        return now - FIRST_WINDOW, None
    last: dict[str, Any] = max(done, key=lambda r: parse_time(str(r["run_started_at"])))
    return max(parse_time(str(last["run_started_at"])), now - WINDOW_CAP), int(last["id"])


def crash_should_post(runs: list[dict[str, Any]], run_id: int) -> bool:
    """A crash is posted once: when the newest earlier run that ran (not a dry run, not skipped while the train was
    disabled) succeeded, or there is none. `runs` is newest first."""
    ran: list[dict[str, Any]] = [
        r
        for r in runs
        if int(r["id"]) != run_id
        and r.get("conclusion") != "skipped"
        and not str(r.get("display_title", "")).endswith(DRY_SUFFIX)
    ]
    return not ran or ran[0].get("conclusion") == "success"


def epoch(runs: list[dict[str, Any]], now: datetime, kickoff_now: bool) -> datetime:
    """E: the latest weekly kickoff time, or the start of a later (non-dry) kickoff run; this run's own start when
    it is a kickoff run."""
    days: int = (now.weekday() - KICKOFF_WEEKDAY) % 7
    slot: datetime = (now - timedelta(days=days)).replace(
        hour=KICKOFF_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if slot > now:
        slot -= timedelta(days=7)
    starts: list[datetime] = [
        parse_time(str(r["run_started_at"]))
        for r in runs
        if str(r.get("display_title", "")) == KICKOFF_TITLE
    ]
    return max([slot, *[s for s in starts if s <= now], *([now] if kickoff_now else [])])


def runner_only(jobs: list[dict[str, Any]]) -> bool:
    """Whether a failed CI run failed only on the runner side: every job that did not pass was cancelled, did not
    start, or failed before running any step (a job never acquired by a runner has no steps)."""
    seen: bool = False
    for job in jobs:
        conclusion: Any = job.get("conclusion")
        if conclusion in ("success", "skipped", "neutral"):
            continue
        if conclusion in ("failure", "timed_out") and job.get("steps"):
            return False
        if conclusion not in ("failure", "timed_out", "cancelled", "startup_failure"):
            return False
        seen = True
    return seen


def releasable(
    code: int,
    out: str,
    err: str,
    tag_exists: Callable[[str], bool],
    tag_on_branch: Callable[[str], bool],
) -> bool:
    """`semantic-release version --print-tag`'s answer: releasable when the printed tag does not exist yet. A tag
    that exists off this branch fails closed (releasing would reuse it, skipping could hide HEAD's changes).
    """
    if code != 0:
        lines: list[str] = err.strip().splitlines()
        raise RuntimeError(
            f"semantic-release exited {code}: {lines[-1][:300] if lines else 'no output'}"
        )
    printed: list[str] = [line.strip() for line in out.splitlines() if line.strip()]
    tag: str = printed[-1] if printed else ""
    if not PRINT_TAG.fullmatch(tag):
        raise RuntimeError(f"semantic-release printed no release tag ({tag[:80]!r})")
    if not tag_exists(tag):
        return True
    if not tag_on_branch(tag):
        raise RuntimeError(
            f"tag {tag} exists but is not on the release branch; resolve the tag by hand"
        )
    return False


def _run(
    args: list[str], cwd: Path | None = None, timeout: float = 900
) -> subprocess.CompletedProcess[str]:
    # Tools run on the repositories' own code without any token.
    env: dict[str, str] = {
        k: v
        for k, v in os.environ.items()
        if "TOKEN" not in k and "WEBHOOK" not in k and not k.startswith("GIT_")
    }
    env.update(GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=timeout
    )


def _checked(args: list[str], cwd: Path | None = None) -> str:
    proc = _run(args, cwd)
    if proc.returncode != 0:
        tail: list[str] = proc.stderr.strip().splitlines()
        raise RuntimeError(
            f"{Path(args[0]).name} {args[1]} failed: {tail[-1][:300] if tail else proc.returncode}"
        )
    return proc.stdout


def _clone(repo: Repo, into: Path, full_history: bool) -> Path:
    depth: list[str] = ["--filter=blob:none"] if full_history else ["--depth", "1"]
    _checked(
        [
            "git",
            "clone",
            "--quiet",
            *depth,
            "--branch",
            repo.branch,
            f"https://github.com/{repo.full}.git",
            str(into),
        ]
    )
    return into


def check_release(repo: Repo) -> bool:
    """Path B of the kickoff: whether the default branch holds a release by the repository's semantic-release."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", full_history=True)
        venv: Path = Path(tmp) / "venv"
        _checked([sys.executable, "-m", "venv", str(venv)])
        _checked(
            [
                str(venv / "bin" / "pip"),
                "install",
                "--quiet",
                "-r",
                str(work / "requirements-release.txt"),
            ]
        )
        proc = _run([str(venv / "bin" / "semantic-release"), "version", "--print-tag"], cwd=work)
        return releasable(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            lambda t: _run(
                ["git", "rev-parse", "--quiet", "--verify", f"refs/tags/{t}^{{commit}}"], work
            ).returncode
            == 0,
            lambda t: _run(
                ["git", "merge-base", "--is-ancestor", f"refs/tags/{t}", "HEAD"], work
            ).returncode
            == 0,
        )


def rust_bump(repo: Repo, crates: dict[str, str]) -> dict[str, str]:
    """The bindings' Cargo.toml, Cargo.lock and THIRD-PARTY-LICENSES.txt with `crates` (name -> version) moved:
    each requirement set, `cargo update -p` per crate, then the license file regenerated."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", full_history=False)
        manifest: Path = work / CARGO_TOML
        text: str = manifest.read_text(encoding="utf-8")
        for crate, version in crates.items():
            pin: Pin | None = find_cargo(text, crate)
            if pin is None:
                raise RuntimeError(f"{crate} is not a dependency in {CARGO_TOML}")
            text = set_pin(text, pin, version)
        manifest.write_text(text, encoding="utf-8")
        for crate in crates:
            _checked(["cargo", "update", "--quiet", "-p", crate], cwd=work)
        if shutil.which("cargo-about") is None:
            _checked(
                [
                    "cargo",
                    "install",
                    "--quiet",
                    "cargo-about",
                    "--version",
                    CARGO_ABOUT,
                    "--locked",
                    "--features",
                    "cli",
                ]
            )
        _checked(["bash", "scripts/check_third_party_licenses.sh", "--update"], cwd=work)
        return {rel: (work / rel).read_text(encoding="utf-8") for rel in RUST_FILES}


class RegistryLike(Protocol):
    def newest_crate(self, crate: str) -> tuple[str, datetime]: ...

    def pypi_upload(self, package: str, version: str) -> datetime | None: ...


class GhLike(Protocol):
    def request(self, method: str, path: str, body: Any = None) -> Any: ...

    def get(self, path: str) -> Any: ...

    def text(self, path: str) -> str: ...


@dataclass
class State:
    """What one repository looks like this run (fetched once; updated by this run's own actions)."""

    releases: list[dict[str, Any]]
    open_prs: list[dict[str, Any]]
    closed_prs: list[dict[str, Any]]
    bump_runs: list[dict[str, Any]]
    publish_runs: list[dict[str, Any]]
    busy: bool = False  # this run dispatched Release: Bump or opened a train PR


@dataclass
class Train:
    cfg: Profile
    gh: Callable[[Repo], GhLike]
    own: GhLike  # this workflow's repository, GITHUB_TOKEN
    own_repo: str
    run_id: int
    registry: RegistryLike
    slack: Slack
    dry_run: bool = False
    kickoff_now: bool = False
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    sleep: Callable[[float], None] = time.sleep
    check: Callable[[Repo], bool] = check_release
    bump_rust: Callable[[Repo, dict[str, str]], dict[str, str]] = rust_bump
    T: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    S: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    E: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    log: list[str] = field(default_factory=list)
    _st: dict[str, State] = field(default_factory=dict)
    _targets: dict[str, dict[str, str] | None] = field(default_factory=dict)
    _newest: dict[str, tuple[str, datetime] | None] = field(default_factory=dict)
    _user: dict[str, dict[str, Any]] = field(default_factory=dict)
    _noop: dict[tuple[str, int], bool] = field(default_factory=dict)
    held: set[str] = field(default_factory=set)

    # -- reads --

    def repo(self, key: str) -> Repo:
        return self.cfg.repos[key]

    def in_w(self, t: datetime) -> bool:
        return self.S < t <= self.T

    def say(self, text: str) -> None:
        self.log.append(text)
        print(text)

    def st(self, key: str) -> State:
        if key not in self._st:
            r: Repo = self.repo(key)
            gh: GhLike = self.gh(r)
            runs: Callable[[str], list[dict[str, Any]]] = lambda wf: (
                []
                if key == "rs"
                else list(
                    gh.get(f"/repos/{r.full}/actions/workflows/{wf}/runs?per_page=30")[
                        "workflow_runs"
                    ]
                )
            )
            self._st[key] = State(
                releases=[
                    x for x in gh.get(f"/repos/{r.full}/releases?per_page=50") if self._admitted(x)
                ],
                open_prs=list(gh.get(f"/repos/{r.full}/pulls?state=open&per_page=100")),
                closed_prs=self._closed_prs(key, gh),
                bump_runs=runs(BUMP_WORKFLOW),
                publish_runs=runs(PUBLISH_WORKFLOW),
            )
        return self._st[key]

    def _closed_prs(self, key: str, gh: GhLike) -> list[dict[str, Any]]:
        """Closed PRs, newest update first, until the page is older than both the window and the newest merged
        train PR seen (a train PR merged later was updated later, so it cannot be further down)."""
        r: Repo = self.repo(key)
        out: list[dict[str, Any]] = []
        for page in range(1, CLOSED_PAGES + 1):
            prs: list[dict[str, Any]] = list(
                gh.get(
                    f"/repos/{r.full}/pulls?state=closed&sort=updated&direction=desc&per_page=100"
                    f"&page={page}"
                )
            )
            out += prs
            merged: list[datetime] = [
                parse_time(str(p["merged_at"]))
                for p in out
                if p.get("merged_at") and str(p["head"]["ref"]).startswith(BRANCH_PREFIX)
            ]
            last: datetime = (
                parse_time(str(prs[-1].get("updated_at") or prs[-1]["created_at"]))
                if prs
                else self.S
            )
            if len(prs) < 100 or (last < self.S and merged and last < max(merged)):
                break
        return out

    def _admitted(self, rel: dict[str, Any]) -> bool:
        return (
            not rel.get("draft")
            and bool(rel.get("published_at"))
            and (self.cfg.prereleases or not rel.get("prerelease"))
        )

    def _own_pr(self, key: str, pr: dict[str, Any]) -> bool:
        return (
            str(((pr.get("head") or {}).get("repo") or {}).get("full_name", "")).lower()
            == self.repo(key).full.lower()
        )

    def train_prs(self, key: str, state: str) -> list[dict[str, Any]]:
        prs: list[dict[str, Any]] = (
            self.st(key).open_prs if state == "open" else self.st(key).closed_prs
        )
        return [
            p
            for p in prs
            if str(p["head"]["ref"]).startswith(BRANCH_PREFIX) and self._own_pr(key, p)
        ]

    def open_train_pr(self, key: str) -> dict[str, Any] | None:
        prs: list[dict[str, Any]] = self.train_prs(key, "open")
        return max(prs, key=lambda p: int(p["number"])) if prs else None

    def is_release_pr(self, key: str, pr: dict[str, Any]) -> bool:
        if key == "rs":
            return str(pr["head"]["ref"]).startswith("release-plz-")
        return bool(RELEASE_PR.fullmatch(str(pr["title"]))) and self._own_pr(key, pr)

    def release_pr_open(self, key: str) -> bool:
        return any(self.is_release_pr(key, p) for p in self.st(key).open_prs)

    def newest_merged_train_pr(self, key: str) -> dict[str, Any] | None:
        merged: list[dict[str, Any]] = [
            p for p in self.train_prs(key, "closed") if p.get("merged_at")
        ]
        return max(merged, key=lambda p: parse_time(str(p["merged_at"]))) if merged else None

    def newest(self, key: str) -> tuple[str, datetime] | None:
        """A Python parent's newest release (version, published_at) as GitHub shows it."""
        if key not in self._newest:
            found: list[tuple[Version, datetime]] = [
                (Version(str(r["tag_name"])), parse_time(str(r["published_at"])))
                for r in self.st(key).releases
                if VERSION_TAG.fullmatch(str(r["tag_name"]))
            ]
            best: tuple[Version, datetime] | None = max(found) if found else None
            self._newest[key] = (str(best[0]), best[1]) if best else None
        return self._newest[key]

    def content(self, key: str, path: str, ref: str) -> str:
        r: Repo = self.repo(key)
        doc: Any = self.gh(r).get(
            f"/repos/{r.full}/contents/{path}?ref={urllib.parse.quote(ref, safe='')}"
        )
        return base64.b64decode(str(doc["content"])).decode("utf-8")

    def pins(self, key: str, ref: str) -> dict[str, str]:
        """Every openjd pin of `key` at `ref`, by requirement name."""
        if key == "model":
            text: str = self.content(key, CARGO_TOML, ref)
            found: dict[str, Pin | None] = {c: find_cargo(text, c) for c in CRATES}
        else:
            text = self.content(key, PYPROJECT, ref)
            names: tuple[str, ...] = (
                ("openjd-sessions", "openjd-model") if key in ("cli", "wa") else ("openjd-model",)
            )
            found = {n: find_python(text, n) for n in names}
        missing: list[str] = [n for n, p in found.items() if p is None]
        if missing:
            raise RuntimeError(f"{self.repo(key).name} pins no {', '.join(missing)}")
        return {n: p.spec for n, p in found.items() if p is not None}

    def wanted(self, key: str, current: dict[str, str]) -> dict[str, str]:
        if key == "model":
            return model_pins(current, {c: self.registry.newest_crate(c)[0] for c in CRATES})
        out: dict[str, str] = dict(current)
        sessions: tuple[str, datetime] | None = (
            self.newest("sessions") if key != "sessions" else None
        )
        model: tuple[str, datetime] | None = self.newest("model")
        if key == "sessions" and model:
            out["openjd-model"] = sessions_pin(current["openjd-model"], model[0])
        elif key == "cli":
            if sessions:
                out["openjd-sessions"] = cli_pin(current["openjd-sessions"], sessions[0])
            if model:
                out["openjd-model"] = cli_pin(current["openjd-model"], model[0])
        elif key == "wa" and sessions:
            at_tag: Pin | None = find_python(
                self.content("sessions", PYPROJECT, sessions[0]), "openjd-model"
            )
            if at_tag is None:
                raise RuntimeError(f"openjd-sessions {sessions[0]} pins no openjd-model")
            out["openjd-sessions"], out["openjd-model"] = wa_pins(
                current["openjd-sessions"], current["openjd-model"], sessions[0], at_tag.spec
            )
        return out

    def targets(self, key: str) -> dict[str, str] | None:
        """The child's full openjd pin set the train wants, or None when its default branch already has it."""
        if key not in self._targets:
            current: dict[str, str] = self.pins(key, self.repo(key).branch)
            want: dict[str, str] = self.wanted(key, current)
            self._targets[key] = want if want != current else None
        return self._targets[key]

    def in_progress(self, key: str) -> bool:
        return any(
            r.get("status") != "completed"
            for r in self.st(key).bump_runs + self.st(key).publish_runs
        )

    def released_after(self, key: str, pr: dict[str, Any]) -> bool:
        merged: datetime = parse_time(str(pr["merged_at"]))
        r: Repo = self.repo(key)
        for rel in self.st(key).releases:
            if parse_time(str(rel["published_at"])) >= merged:
                cmp: Any = self.gh(r).get(
                    f"/repos/{r.full}/compare/{pr['merge_commit_sha']}...{rel['tag_name']}"
                )
                if cmp.get("status") in ("ahead", "identical"):
                    return True
        return False

    def noop_bump(self, key: str, run: dict[str, Any]) -> bool:
        """Whether a completed Release: Bump run released nothing: it succeeded without opening a release PR, or
        `semantic-release --strict version` failed it with "No release will be made" (exit 2). Any other end, or
        a log that cannot be read, is not a no-op."""
        cache: tuple[str, int] = (key, int(run["id"]))
        if cache not in self._noop:
            started: datetime = parse_time(str(run["created_at"]))
            if run.get("conclusion") == "success":
                self._noop[cache] = not any(
                    self.is_release_pr(key, p) and parse_time(str(p["created_at"])) >= started
                    for p in self.st(key).open_prs + self.st(key).closed_prs
                )
            elif run.get("conclusion") == "failure":
                self._noop[cache] = self._no_release_failure(key, int(run["id"]))
            else:
                self._noop[cache] = False
        return self._noop[cache]

    def _no_release_failure(self, key: str, run_id: int) -> bool:
        r: Repo = self.repo(key)
        gh: GhLike = self.gh(r)
        try:
            jobs: Any = gh.get(
                f"/repos/{r.full}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
            )
            failed: list[dict[str, Any]] = [
                j for j in jobs["jobs"] if j.get("conclusion") not in ("success", "skipped")
            ]
            for job in failed:
                steps: list[Any] = [
                    s.get("name")
                    for s in job.get("steps") or []
                    if s.get("conclusion") == "failure"
                ]
                if len(steps) != 1 or steps[0] not in VERSION_STEPS:
                    return False
                log: str = gh.text(f"/repos/{r.full}/actions/jobs/{job['id']}/logs")
                if not NO_RELEASE.search(_ANSI.sub("", log)):
                    return False
            return bool(failed)
        except ApiError as e:
            self.say(f"{key}: cannot read Release: Bump run {run_id} ({e}); treated as not a no-op")
            return False

    def noop_bump_after(self, key: str, t: datetime) -> bool:
        """A completed Release: Bump run after `t` released nothing (see noop_bump)."""
        return any(
            parse_time(str(run["created_at"])) > t
            and run.get("status") == "completed"
            and self.noop_bump(key, run)
            for run in self.st(key).bump_runs
        )

    def settling(self, key: str) -> bool:
        if key == "rs":
            return False  # crates are read from crates.io; its always-open release-plz PR holds nothing
        st: State = self.st(key)
        if st.busy or self.release_pr_open(key) or self.in_progress(key) or self.open_train_pr(key):
            return True
        if self.repo(key).parents and self.targets(key) is not None:
            return True
        m: dict[str, Any] | None = self.newest_merged_train_pr(key)
        return (
            m is not None
            and not self.released_after(key, m)
            and not self.noop_bump_after(key, parse_time(str(m["merged_at"])))
        )

    def ancestors(self, key: str) -> set[str]:
        out: set[str] = set()
        for p in self.repo(key).parents:
            out |= {p} | self.ancestors(p)
        return out

    def user(self, r: Repo) -> dict[str, Any]:
        """The token's user (read once per token)."""
        if r.token_env not in self._user:
            self._user[r.token_env] = dict(self.gh(r).get("/user"))
        return self._user[r.token_env]

    def login(self, r: Repo) -> str:
        return str(self.user(r)["login"])

    def human_touched(self, key: str, pr: dict[str, Any]) -> bool:
        r: Repo = self.repo(key)
        commits: Any = self.gh(r).get(f"/repos/{r.full}/pulls/{pr['number']}/commits?per_page=100")
        return any(str((c.get("author") or {}).get("login", "")) != self.login(r) for c in commits)

    # -- writes --

    def write(self, key: str, what: str, method: str, path: str, body: Any = None) -> Any:
        if self.dry_run:
            self.say(f"{key}: dry run, would {what}")
            return None
        self.say(f"{key}: {what}")
        return self.gh(self.repo(key)).request(method, f"/repos/{self.repo(key).full}{path}", body)

    def close(self, key: str, pr: dict[str, Any], why: str) -> None:
        self.write(
            key,
            f"comment on #{pr['number']}: {why}",
            "POST",
            f"/issues/{pr['number']}/comments",
            {"body": f"Closed by the release train: {why}."},
        )
        self.write(
            key, f"close #{pr['number']}", "PATCH", f"/pulls/{pr['number']}", {"state": "closed"}
        )
        self.delete_branch(key, str(pr["head"]["ref"]))

    def delete_branch(self, key: str, branch: str) -> None:
        try:
            self.write(key, f"delete branch {branch}", "DELETE", f"/git/refs/heads/{branch}")
        except ApiError as e:
            if e.status not in (404, 422):  # already gone
                raise

    def branch_exists(self, key: str, branch: str) -> bool:
        r: Repo = self.repo(key)
        try:
            self.gh(r).get(f"/repos/{r.full}/git/ref/heads/{branch}")
            return True
        except ApiError as e:
            if e.status == 404:
                return False
            raise

    def title(self, key: str, tgt: dict[str, str], current: dict[str, str]) -> str:
        changed: list[str] = [n for n in tgt if tgt[n] != current.get(n)]
        if key == "model":
            return f"chore(deps): bump openjd-rs crates ({', '.join(f'{c} {tgt[c]}' for c in changed)})"
        if key == "sessions":
            return f"feat!: Require openjd-model {_floor(tgt['openjd-model'])}"
        if key == "cli":
            caps: list[str] = [
                f"{n} < {_bound(tgt[n], '<')}"
                for n in ("openjd-sessions", "openjd-model")
                if n in changed
            ]
            return f"chore(deps): allow {' and '.join(caps)}"
        return (
            f"chore(deps): bump openjd-sessions to {_bound(tgt['openjd-sessions'], '==')} and openjd-model to "
            f"{_floor(tgt['openjd-model'])}"
        )

    def open_bump_pr(self, key: str, tgt: dict[str, str]) -> dict[str, Any]:
        """A fresh branch from the base head with one commit of only the pin files, and its PR."""
        r: Repo = self.repo(key)
        branch: str = branch_name(tgt)
        if self.branch_exists(key, branch):
            self.delete_branch(key, branch)  # a partial step of an earlier run
        current: dict[str, str] = self.pins(key, r.branch)
        if key == "model":
            files: dict[str, str] = self.bump_rust(
                r, {c: v for c, v in tgt.items() if v != current.get(c)}
            )
        else:
            text: str = self.content(key, PYPROJECT, r.branch)
            for name in sorted(tgt, key=lambda n: -_require(find_python(text, n)).start):
                text = set_pin(text, _require(find_python(text, name)), tgt[name])
            files = {PYPROJECT: text}
        title: str = self.title(key, tgt, current)
        lines: list[str] = [
            f"- `{n}`: `{current.get(n, '')}` -> `{v}`"
            for n, v in tgt.items()
            if v != current.get(n)
        ]
        body: str = (
            "The release train moves these pins to the newest parent releases:\n\n"
            + "\n".join(lines)
        )
        if key == "wa":
            body += "\n\nThe comment above the openjd-sessions pin is not updated by the train."
        body += "\n\nMerge with this title as the squash subject; the train then runs this repository's Release: Bump."
        if self.dry_run:
            self.say(
                f"{key}: dry run, would open {branch} from {r.branch}: {title} ({', '.join(sorted(files))})"
            )
            return {"number": 0, "head": {"ref": branch}}
        gh: GhLike = self.gh(r)
        login: str = self.login(r)
        email: str = f"{self.user(r)['id']}+{login}@users.noreply.github.com"
        head: str = str(gh.get(f"/repos/{r.full}/git/ref/heads/{r.branch}")["object"]["sha"])
        tree: str = str(gh.get(f"/repos/{r.full}/git/commits/{head}")["tree"]["sha"])
        new_tree: Any = gh.request(
            "POST",
            f"/repos/{r.full}/git/trees",
            {
                "base_tree": tree,
                "tree": [
                    {"path": p, "mode": "100644", "type": "blob", "content": t}
                    for p, t in sorted(files.items())
                ],
            },
        )
        commit: Any = gh.request(
            "POST",
            f"/repos/{r.full}/git/commits",
            {
                "message": f"{title}\n\n{body}\n\nSigned-off-by: {login} <{email}>",
                "tree": new_tree["sha"],
                "parents": [head],
                "author": {"name": login, "email": email},
            },
        )
        gh.request(
            "POST",
            f"/repos/{r.full}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": commit["sha"]},
        )
        pr: Any = gh.request(
            "POST",
            f"/repos/{r.full}/pulls",
            {"title": title, "head": branch, "base": r.branch, "body": body},
        )
        self.say(f"{key}: opened #{pr['number']} {title}")
        self.st(key).busy = True
        return dict(pr)

    def dispatch(self, key: str) -> None:
        r: Repo = self.repo(key)
        before: set[int] = {int(x["id"]) for x in self.st(key).bump_runs}
        self.write(
            key,
            f"dispatch Release: Bump on {r.branch}",
            "POST",
            f"/actions/workflows/{BUMP_WORKFLOW}/dispatches",
            {"ref": r.branch},
        )
        self.st(key).busy = True
        if not self.dry_run:
            self.wait_for_run(key, before)

    def wait_for_run(self, key: str, before: set[int]) -> bool:
        """Poll the run list until the dispatched run shows up (up to 60 s), so the next run sees it."""
        r: Repo = self.repo(key)
        waited: float = 0.0
        while True:
            runs: Any = self.gh(r).get(
                f"/repos/{r.full}/actions/workflows/{BUMP_WORKFLOW}/runs?per_page=10"
            )
            if any(int(x["id"]) not in before for x in runs["workflow_runs"]):
                return True
            if waited >= WAIT_FOR_RUN_S:
                self.say(
                    f"{key}: the dispatched Release: Bump run did not show up within {WAIT_FOR_RUN_S:.0f} s"
                )
                return False
            self.sleep(WAIT_POLL_S)
            waited += WAIT_POLL_S

    # -- the steps --

    def edge(self, key: str) -> str:
        waiting: list[str] = [p for p in self.repo(key).parents if self.settling(p)]
        if waiting:
            return f"waiting for {', '.join(waiting)}"
        tgt: dict[str, str] | None = self.targets(key)
        pr: dict[str, Any] | None = self.open_train_pr(key)
        if tgt is None:
            if pr is not None and not self.human_touched(key, pr):
                self.close(key, pr, "the pins are already updated")
                self.close_others(key, pr, "the pins are already updated")
                return f"closed #{pr['number']}"
            return "pins current"
        if self.cfg.registry_gate:
            missing: list[str] = [
                p
                for p in self.repo(key).parents
                if p != "rs"
                and self.newest(p)
                and self.registry.pypi_upload(self.repo(p).package, _req(self.newest(p))[0]) is None
            ]
            if missing:
                return f"waiting for {', '.join(missing)} on PyPI"
        branch: str = branch_name(tgt)
        if pr is None:
            r: Repo = self.repo(key)
            closed: Any = self.gh(r).get(
                f"/repos/{r.full}/pulls?state=closed&head={r.owner}:{branch}&per_page=100"
            )
            if any(not p.get("merged_at") and self._own_pr(key, p) for p in closed):
                return f"{branch} was declined by a human"
            new: dict[str, Any] = self.open_bump_pr(key, tgt)
            return "dry run" if self.dry_run else f"opened #{new['number']}"
        if self.pins(key, str(pr["head"]["sha"])) == tgt:
            self.close_others(key, pr, f"superseded by #{pr['number']}")
            return f"#{pr['number']} is current"
        if not self.human_touched(key, pr):
            new = self.open_bump_pr(key, tgt)
            self.close(key, pr, f"superseded by #{new['number']}")
            self.close_others(key, pr, f"superseded by #{new['number']}")
            return f"superseded #{pr['number']} by #{new['number']}"
        self.close_others(key, pr, f"superseded by #{pr['number']}")
        latest: list[datetime] = [
            n[1] for n in (self.newest_parent(p) for p in self.repo(key).parents) if n
        ]
        if latest and self.in_w(max(latest)):
            self.post_pr(
                "bump_ci_failed",
                key,
                pr,
                "stale",
                f"newer parent releases are out and a person changed bump PR #{pr['number']}",
            )
        return f"#{pr['number']} is stale and human-touched"

    def close_others(self, key: str, keep: dict[str, Any], why: str) -> None:
        """Close every open train PR older than `keep` that no person has changed."""
        for other in self.train_prs(key, "open"):
            if int(other["number"]) < int(keep["number"]) and not self.human_touched(key, other):
                self.close(key, other, why)

    def newest_parent(self, key: str) -> tuple[str, datetime] | None:
        if key == "rs":
            found: list[tuple[str, datetime]] = [self.registry.newest_crate(c) for c in CRATES]
            return max(found, key=lambda x: x[1])
        return self.newest(key)

    def release_merged(self, key: str) -> str:
        m: dict[str, Any] | None = self.newest_merged_train_pr(key)
        if m is not None:
            self.delete_merged_branch(key, m)
        if (
            m is None
            or self.release_pr_open(key)
            or self.st(key).busy
            or self.released_after(key, m)
        ):
            return ""
        merged: datetime = parse_time(str(m["merged_at"]))
        if any(parse_time(str(x["created_at"])) > merged for x in self.st(key).bump_runs):
            return ""
        self.dispatch(key)
        return f"dispatched Release: Bump for merged #{m['number']}"

    def delete_merged_branch(self, key: str, m: dict[str, Any]) -> None:
        """A merged bump PR's branch is deleted (the repository may not delete head branches on merge), unless an open
        PR uses it."""
        branch: str = str(m["head"]["ref"])
        if any(str(p["head"]["ref"]) == branch for p in self.st(key).open_prs):
            return
        if self.branch_exists(key, branch):
            self.delete_branch(key, branch)

    def kickoff(self, key: str) -> str:
        if key == "rs":
            if self.in_w(self.E) and self.release_pr_open("rs"):
                pr: dict[str, Any] = next(
                    p for p in self.st("rs").open_prs if self.is_release_pr("rs", p)
                )
                self.post_pr(
                    "release_pr_opened",
                    "rs",
                    pr,
                    "",
                    "release-plz PR; close and reopen it to run CI",
                )
            return ""
        if self.T > self.E + KICKOFF_TTL:
            return ""
        st: State = self.st(key)
        if (
            st.busy
            or any(parse_time(str(x["published_at"])) >= self.E for x in st.releases)
            or any(parse_time(str(x["created_at"])) >= self.E for x in st.bump_runs)
        ):
            return ""
        waiting: list[str] = sorted(
            a for a in self.ancestors(key) if a != "rs" and self.settling(a)
        )
        if waiting or (
            self.repo(key).parents and (self.targets(key) is not None or self.open_train_pr(key))
        ):
            self.held.add(key)
            return f"kickoff held ({', '.join(waiting) or 'own bump pending'})"
        if not self.check(self.repo(key)):
            return "kickoff: nothing releasable"
        self.dispatch(key)
        return "kickoff dispatched Release: Bump"

    # -- notify --

    def post_pr(self, event: str, key: str, pr: dict[str, Any], status: str, reason: str) -> None:
        r: Repo = self.repo(key)
        titles: dict[str, str] = {
            "bump_pr_opened": f"{r.full} bump PR #{pr['number']} ready to review",
            "bump_ci_failed": f"{r.full} bump PR #{pr['number']} needs a fix",
            "release_pr_opened": f"{r.full} release PR #{pr['number']} ready to merge",
        }
        match: re.Match[str] | None = RELEASE_PR.fullmatch(str(pr.get("title", "")))
        self.slack.post(
            self.slack.payload(
                event,
                r.full,
                titles[event],
                version=match.group(1) if match else "",
                status=status,
                reason=reason,
                link=str(pr.get("html_url", f"https://github.com/{r.full}/pull/{pr['number']}")),
                action=f"fix {r.name} {pr['number']}" if event == "bump_ci_failed" else "",
            )
        )

    def notify_observed(self, key: str) -> None:
        r: Repo = self.repo(key)
        st: State = self.st(key)
        for rel in st.releases:
            published: datetime = parse_time(str(rel["published_at"]))
            tag: str = str(rel["tag_name"])
            crate: re.Match[str] | None = CRATE_TAG.fullmatch(tag)
            name, version = (crate.group(1), crate.group(2)) if crate else (r.package, tag)
            if self.in_w(published):
                self.slack.post(
                    self.slack.payload(
                        "released",
                        r.full,
                        f"Released {name} {version}",
                        version,
                        "released",
                        "",
                        str(rel.get("html_url", "")),
                    )
                )
            if (
                key == "model"
                and VERSION_TAG.fullmatch(tag)
                and self.T - published < timedelta(days=3)
            ):
                self._new_model(rel, published)
        for pr in st.open_prs + st.closed_prs:
            if not self.in_w(parse_time(str(pr["created_at"]))):
                continue
            if self.is_release_pr(key, pr):
                self.post_pr(
                    "release_pr_opened",
                    key,
                    pr,
                    "awaiting merge",
                    (
                        "release-plz PR; close and reopen it to run CI"
                        if key == "rs"
                        else "Release: Bump opened the release PR"
                    ),
                )
            elif pr in self.train_prs(key, "open") + self.train_prs(key, "closed"):
                self.post_pr(
                    "bump_pr_opened",
                    key,
                    pr,
                    "awaiting review",
                    "the release train opened a bump PR",
                )
        pr0: dict[str, Any] | None = self.open_train_pr(key) if key != "rs" else None
        if pr0 is not None:
            self._ci_failed(key, pr0)
        for run in st.bump_runs + st.publish_runs:
            ended: str = RUN_ENDS.get(str(run.get("conclusion")), "")
            if not ended or not self.in_w(parse_time(str(run["updated_at"]))):
                continue
            if run in st.bump_runs and self.noop_bump(key, run):
                self.say(f"{key}: {run['name']} released nothing; not posted")
                continue
            self.slack.post(
                self.slack.payload(
                    "workflow_error",
                    r.full,
                    f"{r.full}: {run['name']} {ended}",
                    status="failed",
                    reason=f"{run['name']} {ended}",
                    link=str(run.get("html_url", "")),
                )
            )

    def _new_model(self, rel: dict[str, Any], published: datetime) -> None:
        version: str = str(rel["tag_name"])
        if self.cfg.registry_gate:
            uploaded: datetime | None = self.registry.pypi_upload("openjd-model", version)
        else:
            assets: list[datetime] = [
                parse_time(str(a["created_at"])) for a in rel.get("assets") or []
            ]
            uploaded = min(assets) if assets else None
        if uploaded is None:
            return  # not on PyPI yet: its event time is the upload time, in a later window
        if self.in_w(max(published + PYPI_LAG, uploaded)):
            self.slack.post(
                self.slack.payload(
                    "new_model_on_pypi",
                    self.repo("model").full,
                    f"openjd-model {version} is on PyPI",
                    version,
                    "on PyPI" if self.cfg.registry_gate else "fork prerelease",
                    f"openjd-model {version}",
                    f"https://pypi.org/project/openjd-model/{version}/",
                    f"import openjd-model {version}",
                )
            )

    def _ci_failed(self, key: str, pr: dict[str, Any]) -> None:
        r: Repo = self.repo(key)
        gh: GhLike = self.gh(r)
        runs: Any = gh.get(
            f"/repos/{r.full}/actions/runs?head_sha={pr['head']['sha']}&event=pull_request"
            f"&per_page=50"
        )
        for run in runs["workflow_runs"]:
            if (
                run.get("name") not in r.ci
                or int(run.get("run_attempt", 1)) != 1
                or run.get("conclusion") != "failure"
                or not self.in_w(parse_time(str(run["updated_at"])))
            ):
                continue
            jobs: Any = gh.get(
                f"/repos/{r.full}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"
            )
            if runner_only(list(jobs["jobs"])):
                self.say(
                    f"{key}: {run['name']} on #{pr['number']} failed on the runners only; not posted"
                )
                continue
            self.post_pr(
                "bump_ci_failed",
                key,
                pr,
                "ci_failed",
                f"{run['name']} failed on bump PR #{pr['number']}",
            )

    def prev_errors(self, s_run: int | None) -> set[str]:
        """The repositories the S run annotated as failing."""
        if s_run is None:
            return set()
        out: set[str] = set()
        jobs: Any = self.own.get(f"/repos/{self.own_repo}/actions/runs/{s_run}/jobs?per_page=100")
        for job in jobs["jobs"]:
            for note in self.own.get(
                f"/repos/{self.own_repo}/check-runs/{job['id']}/annotations?per_page=100"
            ):
                if note.get("title") == ERROR_TITLE:
                    out.add(str(note.get("message", "")).split(":", 1)[0])
        return out

    def acted(self) -> bool:
        """Whether any repository released, opened a release PR or was held since the epoch (💤 is then moot)."""
        if any(s.busy for s in self._st.values()) or self.held:
            return True
        return any(
            parse_time(str(x["published_at"])) >= self.E
            for k in ORDER[1:]
            for x in self.st(k).releases
        ) or any(
            self.is_release_pr(k, p) and parse_time(str(p["created_at"])) >= self.E
            for k in ORDER[1:]
            for p in self.st(k).open_prs + self.st(k).closed_prs
        )

    def error(self, errors: dict[str, str], key: str, e: Exception) -> None:
        """Annotate the run with `key`'s error; the annotation is how the next run knows it was failing."""
        errors[key] = f"{type(e).__name__}: {e}".replace("\n", " ")[:500]
        print(f"::warning title={ERROR_TITLE}::{key}: {errors[key]}")
        self.log.append(f"{key}: ERROR {errors[key]}")

    def run(self) -> int:
        """One poll. Only a failure to read this workflow's own runs fails the run (the window then stays put)."""
        self.T = self.now()
        runs: list[dict[str, Any]] = list(
            self.own.get(
                f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/runs?per_page=100"
            )["workflow_runs"]
        )
        own: list[dict[str, Any]] = [r for r in runs if int(r["id"]) == self.run_id]
        if own:
            self.T = parse_time(str(own[0]["run_started_at"]))
        self.S, s_run = window(runs, self.run_id, self.T)
        prev: set[str] = self.prev_errors(s_run)
        self.E = epoch(runs, self.T, self.kickoff_now)
        self.say(
            f"Window ({_iso(self.S)}, {_iso(self.T)}], epoch {_iso(self.E)}, profile {self.cfg.name}"
            f"{', dry run' if self.dry_run else ''}; previously failing: {', '.join(sorted(prev)) or 'none'}"
        )
        errors: dict[str, str] = {}
        for key in ORDER:
            try:
                self.notify_observed(key)
            except (
                Exception
            ) as e:  # noqa: BLE001 - one repository's error (an expired token) never stops the others
                self.error(errors, key, e)
        for key in ORDER:
            if key in errors:
                continue  # its state could not be read
            try:
                steps: list[str] = []
                if self.repo(key).parents:
                    steps += [self.edge(key), self.release_merged(key)]
                steps.append(self.kickoff(key))
                self.say(f"{key}: {'; '.join(s for s in steps if s) or 'nothing to do'}")
            except Exception as e:  # noqa: BLE001 - one repository's error never stops the others
                self.error(errors, key, e)
        for key in sorted(errors.keys() - prev):
            r: Repo = self.repo(key)
            self.slack.post(
                self.slack.payload(
                    "workflow_error",
                    r.full,
                    f"{r.full}: the release train failed",
                    status="failed",
                    reason=errors[key][:300],
                    link=f"https://github.com/{self.own_repo}/actions/runs/{self.run_id}",
                )
            )
        if self.in_w(self.E) and self.T <= self.E + KICKOFF_TTL and not errors and not self.acted():
            self.slack.post(
                self.slack.payload(
                    "kickoff_idle", self.own_repo, "kickoff ran: nothing releasable", status="idle"
                )
            )
        return 0


def _req(x: tuple[str, datetime] | None) -> tuple[str, datetime]:
    if x is None:
        raise RuntimeError("no release")
    return x


def _require(pin: Pin | None) -> Pin:
    if pin is None:
        raise RuntimeError("a pin vanished from pyproject.toml")
    return pin


def _floor(spec: str) -> str:
    return str(_bound(spec, ">="))


# -- entry points -----------------------------------------------------------------------------------------------


def _summary(lines: list[str]) -> None:
    path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")


def _setup() -> tuple[Profile, Callable[[Repo], Gh], Gh, Slack, Http]:
    own: str = os.environ["GITHUB_REPOSITORY"]
    owner: str = own.split("/", 1)[0]
    cfg: Profile = profile(
        os.environ.get("RT_PROFILE", "").strip()
        or ("upstream" if owner == "OpenJobDescription" else "fork"),
        owner,
    )
    http: Http = Http()
    clients: dict[str, Gh] = {}

    def gh_for(r: Repo) -> Gh:
        if r.token_env not in clients:
            token: str = os.environ.get(r.token_env, "").strip()
            if not token:
                raise RuntimeError(f"the {r.token_env} secret is not set")
            clients[r.token_env] = Gh(token, http)
        return clients[r.token_env]

    slack: Slack = Slack(
        os.environ.get("SLACK_WEBHOOK_URL", ""),
        os.environ.get("SLACK_WEBHOOK_URL_ACTION", ""),
        cfg.name == "fork",
        os.environ.get("RT_DRY_RUN", "") == "true",
    )
    return cfg, gh_for, Gh(os.environ["GITHUB_TOKEN"], http), slack, http


def main(argv: list[str]) -> int:
    dry: bool = os.environ.get("RT_DRY_RUN", "") == "true"
    if os.environ.get("RT_ENABLED", "") != "true" and not dry:
        print("The release train is disabled (set the RELEASE_TRAIN_ENABLED variable to true).")
        return 0
    cfg, gh_for, own, slack, http = _setup()
    own_repo: str = os.environ["GITHUB_REPOSITORY"]
    run_id: int = int(os.environ["GITHUB_RUN_ID"])
    if argv[1:] == ["crash"]:
        # The script failed before or while posting: post once, when the previous non-dry run succeeded.
        runs: list[dict[str, Any]] = own.get(
            f"/repos/{own_repo}/actions/workflows/{SELF_WORKFLOW}/runs?status=completed&per_page=20"
        )["workflow_runs"]
        if crash_should_post(runs, run_id):
            slack.post(
                slack.payload(
                    "workflow_error",
                    own_repo,
                    f"{own_repo}: Release train failed",
                    status="failed",
                    reason="the release train run failed",
                    link=f"https://github.com/{own_repo}/actions/runs/{run_id}",
                )
            )
        return 0
    train: Train = Train(
        cfg,
        gh_for,
        own,
        own_repo,
        run_id,
        Registry(http),
        slack,
        dry_run=dry,
        kickoff_now=os.environ.get("RT_KICKOFF", "") == "true",
    )
    try:
        return train.run()
    finally:
        _summary(train.log + [f"Slack: {b['title']}" for b in slack.sent])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
