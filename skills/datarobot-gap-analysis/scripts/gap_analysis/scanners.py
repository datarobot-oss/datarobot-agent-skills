# Copyright (c) 2026 DataRobot, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Layer 1 — deterministic scanners.

Prefers off-the-shelf tools (detect-secrets, pip-audit, semgrep) when installed,
and falls back to a built-in regex secret scanner + manifest parsing so the
engine always produces Layer-1 results offline. Never emits a raw secret value.
"""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .inventory import (
    _DEF_EXCLUDE,
    _iter_files,
    git_ignore,
    glob_match,
    is_generated_report,
    is_ignored,
)
from .llm import brief_error
from .models import Finding, Severity
from .taxonomy import Condition, Taxonomy

# Vendor + generic credential patterns. Group 'val' is the secret (never emitted).
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("OpenAI key", re.compile(r"\b(sk-[A-Za-z0-9]{20,})")),
    ("AWS access key id", re.compile(r"\b(AKIA[0-9A-Z]{16})\b")),
    ("Slack token", re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})")),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,})")),
    ("Google API key", re.compile(r"\b(AIza[0-9A-Za-z_\-]{30,})")),
    (
        "Private key block",
        re.compile(r"(-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"),
    ),
    (
        "Generic credential assignment",
        # The name may carry any prefix (DB_PASSWORD, STRIPE_API_KEY,
        # AWS_SECRET_ACCESS_KEY) and an optional _ID/_VALUE style suffix; `_`
        # is a word character, so a bare \b would never see them. The value
        # may be quoted (source) or bare (.env, YAML, INI); a bare value ends
        # at whitespace or at a `#` that starts a comment (a `#` inside the
        # value is kept). Names ending in _FILE/_PATH/_URL name a location,
        # not a credential.
        re.compile(
            r"(?i)(?<![A-Za-z0-9])"
            r"[A-Za-z0-9_.\-]*?"
            r"(?:api[_-]?key|secret|token|password|passwd|access[_-]?key|credential)"
            r"(?:[_-]?(?:id|value|str|string|key))?"
            r"(?![A-Za-z0-9_-]*(?:file|path|url|name|env|var)\b)"
            r"\s*[:=]\s*(?:['\"]([^'\"]{8,})['\"]|((?:[^\s'\"#]|#(?!\s))(?:[^\s'\"#]|#(?!\s)){7,}))"
        ),
    ),
]

# Values that look credential-shaped but are obviously placeholders.
_PLACEHOLDER = re.compile(
    r"(?i)(your[_-]?|example|placeholder|xxx+|<.*>|\$\{|change[_-]?me|dummy|test|fake)"
)

_LOG_CALL = re.compile(
    r"(?i)\b(print|console\.(log|error|warn|info)|logger?\.\w+|logging\.\w+|trace)\s*\("
)

# Credential-shaped strings under these paths are fixtures or build output.
_NOISE_PATH = re.compile(
    r"(^|/)(tests?|__tests__|testdata|test_data|fixtures|__mocks__|__snapshots__)/"
    r"|(^|/)(test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(test|spec)\.[^/]+|conftest\.py)$"
    r"|(^|/)static/assets/"
    r"|\.(bundle|chunk)\.js$"
)
# Real credentials are single tokens; structure means code, not a secret.
_NOT_SECRET_CHARS = re.compile(r"[\s(){}\[\]<>;,|`\\]")
# Hyphen or underscore separated words ("first-user-api-key") are labels, not keys.
_WORDS_ONLY = re.compile(r"[a-z]+([-_][a-z]+)*", re.IGNORECASE)
_HEX = re.compile(r"[A-Fa-f0-9]{20,}")
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9+/=_.-]{24,}")


_EDGE_PUNCT = re.compile(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$")


def _credential_shaped(value: str) -> bool:
    """Whether a value looks like a generated credential rather than a label.

    Generated secrets mix character classes or are long hex/base64 runs; the
    generic assignment pattern alone matches every placeholder in a fixture.
    A `::` marks a resource URN or a scoped type name, never a secret.
    """
    core = _EDGE_PUNCT.sub("", value)
    if len(core) < 12 or _WORDS_ONLY.fullmatch(core) or "::" in value:
        return False
    classes = sum(
        bool(re.search(pat, value))
        for pat in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]")
    )
    if classes >= 3:
        return True
    if _HEX.fullmatch(value):
        return True
    return bool(_TOKEN_CHARS.fullmatch(value) and re.search(r"[0-9]", value))


_MINIFIED_LINE_CHARS = 2000

_NON_RUNTIME_SAST_PATHS = [
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/fixtures/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "**/*.spec.*",
    "**/*.test.*",
    "**/infra/**",
    "**/migrations/**",
    "**/alembic/**",
    "**/alembic*.py",
    "**/.github/**",
]
_SUPPLY_CHAIN_RULE = re.compile(
    r"github-actions|package_managers\.|supply-chain|dependabot|cooldown|release-age|pinned",
    re.IGNORECASE,
)
_CREDENTIAL_RULE = re.compile(r"credential|secret|password", re.IGNORECASE)


def _redact(label: str, value: str) -> str:
    tail = value[-4:] if len(value) >= 8 else ""
    return f"{label} (…{tail})" if tail else label


_KEY_NAME = re.compile(r"[A-Za-z0-9_.\-]+")


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _names_itself(match_text: str, value: str) -> bool:
    """`apiTokenCredential: ApiTokenCredential` assigns a type name, not a secret."""
    key = _KEY_NAME.match(match_text)
    if not key:
        return False
    return _alnum(key.group(0)) == _alnum(_EDGE_PUNCT.sub("", value))


def _scan_text_for_secrets(text: str) -> list[tuple[int, str, str, str]]:
    """Return (line_no, label, redacted, raw_value) for each match."""
    out = []
    for i, line in enumerate(text.splitlines(), start=1):
        for label, pat in _SECRET_PATTERNS:
            for m in pat.finditer(line):
                value = next((g for g in m.groups() if g), m.group(0))
                if _PLACEHOLDER.search(value) or _NOT_SECRET_CHARS.search(value):
                    continue
                if label == "Generic credential assignment" and (
                    not _credential_shaped(value) or _names_itself(m.group(0), value)
                ):
                    continue
                out.append((i, label, _redact(label, value), value))
    return out


def run_secret_scan(
    workspace: str | Path, taxonomy: Taxonomy, exclude: list[str] | None = None
) -> tuple[list[Finding], list[str]]:
    """Produce SEC-002/003/004/006 findings. Returns (findings, notes)."""
    root = Path(workspace)
    exclude = (exclude or []) + _DEF_EXCLUDE
    notes: list[str] = []
    findings: list[Finding] = []

    c002 = taxonomy.get("SEC-002")
    c003 = taxonomy.get("SEC-003")
    c004 = taxonomy.get("SEC-004")
    c006 = taxonomy.get("SEC-006")

    # value -> list of (file) for SEC-006 cross-env duplicate detection
    value_locations: dict[str, list[str]] = {}
    skipped_fixtures = 0
    skipped_generated = 0

    for p, rel in _iter_files(root, exclude):
        if p.suffix.lower() not in {
            ".py",
            ".ts",
            ".js",
            ".tsx",
            ".jsx",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".env",
            ".cfg",
            ".ini",
        } and not p.name.lower().startswith(".env"):
            continue
        if _NOISE_PATH.search(rel):
            skipped_fixtures += 1
            continue
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            continue
        lines = text.splitlines()
        if any(len(line) > _MINIFIED_LINE_CHARS for line in lines):
            skipped_generated += 1
            continue
        for line_no, label, redacted, raw in _scan_text_for_secrets(text):
            value_locations.setdefault(raw, []).append(rel)
            is_config = bool(
                rel.lower().endswith((".env", ".yaml", ".yml", ".json"))
                or "docker-compose" in rel.lower()
                or Path(rel).name.lower().startswith(".env")
            )
            line_text = lines[line_no - 1] if line_no - 1 < len(lines) else ""
            logged = bool(_LOG_CALL.search(line_text))

            if logged and c004:
                findings.append(
                    _mk(
                        c004,
                        rel,
                        line_no,
                        _redact(label, raw),
                        "Credential-shaped value passed to a log/print/trace call.",
                    )
                )
            elif is_config and c003:
                findings.append(
                    _mk(
                        c003,
                        rel,
                        line_no,
                        redacted,
                        "Credential found in checked-in configuration.",
                    )
                )
            elif c002:
                findings.append(
                    _mk(
                        c002,
                        rel,
                        line_no,
                        redacted,
                        "Hardcoded credential-shaped string in source/config.",
                    )
                )

    # SEC-006 — same secret value across >1 environment file
    if c006:
        for raw, locs in value_locations.items():
            env_locs = sorted({loc for loc in locs if _looks_env(loc)})
            if len(env_locs) > 1:
                findings.append(
                    _mk(
                        c006,
                        env_locs[0],
                        None,
                        _redact("shared secret", raw),
                        "Identical secret value appears in multiple environment configs: "
                        + ", ".join(env_locs),
                    )
                )

    if skipped_fixtures or skipped_generated:
        notes.append(
            f"Secret scan skipped {skipped_fixtures} test/fixture file(s) and "
            f"{skipped_generated} generated/minified file(s)."
        )
    return findings, notes


def _looks_env(rel: str) -> bool:
    low = rel.lower()
    if Path(rel).name.lower().startswith(".env"):
        return True
    return low.endswith((".env", ".yaml", ".yml", ".json")) and any(
        tag in low for tag in ("dev", "staging", "stage", "prod")
    )


def _export_uv_locks(root: Path, notes: list[str]) -> list[tuple[Path, str]]:
    """Resolve each uv.lock to a pinned requirements file pip-audit can read.

    Returns (exported file, lockfile path relative to the repo). Exports land in a
    temp directory so the analysed checkout is never modified; a bare `pip-audit`
    on a pyproject-only repo would audit the running interpreter instead.
    """
    locks = [
        p
        for p in root.rglob("uv.lock")
        if not {"node_modules", ".venv", "venv"} & set(p.parts)
        and not is_ignored(root, p)
    ]
    if not locks:
        return []
    if not shutil.which("uv"):
        notes.append("SEC-010: uv not installed, uv.lock files not audited.")
        return []
    scratch = Path(tempfile.mkdtemp(prefix="gap-audit-"))
    out: list[tuple[Path, str]] = []
    for lock in locks:
        rel = lock.relative_to(root).as_posix()
        target = scratch / (rel.replace("/", "__") + ".txt")
        try:
            proc = subprocess.run(
                [
                    "uv",
                    "export",
                    "--frozen",
                    "--no-hashes",
                    "--no-emit-project",
                    "--format",
                    "requirements-txt",
                    "--directory",
                    str(lock.parent),
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                notes.append(
                    f"SEC-010: uv export failed for {rel}: {proc.stderr.strip()[:200]}"
                )
                continue
            target.write_text(proc.stdout)
            out.append((target, rel))
        except (OSError, subprocess.TimeoutExpired) as e:
            notes.append(f"SEC-010: uv export failed for {rel}: {e}")
    return out


_WAIVER_ID_RE = re.compile(
    r"\b(CVE-\d{4}-\d+|GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}|PYSEC-\d{4}-\d+)\b"
)


def _cve_waivers(root: Path) -> set[str]:
    """Advisory ids the repo has already reviewed and waived in trivy-ignore.rego."""
    ids: set[str] = set()
    for p in root.glob("**/trivy-ignore.rego"):
        if not {"node_modules", ".venv", "venv"} & set(p.parts):
            ids.update(_WAIVER_ID_RE.findall(_read(p)))
    return ids


def _audit_one(root: Path, target: Path) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "pip-audit",
            "-f",
            "json",
            "--no-deps",
            "--disable-pip",  # pinned exports need no resolver; pip-less interpreters must not fail
            "--progress-spinner",
            "off",
            "-r",
            str(target),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if not proc.stdout.strip():
        # pip-audit exits non-zero both on findings (with JSON) and on failure
        # (without); only the empty-output case is an error.
        raise RuntimeError(
            f"pip-audit produced no output (exit {proc.returncode}): "
            f"{proc.stderr.strip()[-300:] or 'no stderr'}"
        )
    data = json.loads(proc.stdout)
    deps = data.get("dependencies", data) if isinstance(data, dict) else data
    return deps if isinstance(deps, list) else []


def run_sca(
    workspace: str | Path, taxonomy: Taxonomy, offline: bool = False
) -> tuple[list[Finding], list[str]]:
    """SEC-010: Python dependency vulnerabilities via pip-audit, one finding per
    vulnerable package and manifest. Advisories waived in trivy-ignore.rego are
    dropped and counted in the notes. Each finding takes the worst GitHub
    rating of its advisories, looked up on OSV (pip-audit reports none);
    `offline` skips the lookup and keeps the check's default."""
    root = Path(workspace)
    notes: list[str] = []
    findings: list[Finding] = []
    cond = taxonomy.get("SEC-010")
    if not cond:
        return findings, notes
    if not shutil.which("pip-audit"):
        notes.append("SEC-010: pip-audit not installed — dependency CVE scan skipped.")
        return findings, notes

    targets: list[tuple[Path, str]] = [
        (p, p.relative_to(root).as_posix())
        for p in root.rglob("requirements*.txt")
        if not {"node_modules", ".venv", "venv"} & set(p.parts)
        and not is_ignored(root, p)
    ]
    targets += _export_uv_locks(root, notes)
    if not targets:
        notes.append(
            "SEC-010: no requirements*.txt or uv.lock found, Python dependency CVE scan skipped."
        )
        return findings, notes
    waived_ids = _cve_waivers(root)
    waived = 0
    hits: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_audit_one, root, tgt): rel for tgt, rel in targets}
        for fut, rel in futures.items():
            try:
                deps = fut.result()
            except Exception as e:  # noqa: BLE001
                notes.append(f"SEC-010: pip-audit failed on {rel}: {e}")
                continue
            for dep in deps:
                vulns = []
                for vuln in dep.get("vulns", []) or []:
                    ids = {vuln.get("id", "")} | set(vuln.get("aliases", []) or [])
                    if ids & waived_ids:
                        waived += 1
                        continue
                    vulns.append(vuln)
                if vulns:
                    hits.append((rel, dep, vulns))

    ratings: dict[str, str] = {}
    unique = {str(v.get("id") or ""): v for _rel, _dep, vs in hits for v in vs}
    unique.pop("", None)
    if cond.severity_overridden:
        pass  # the policy pins SEC-010's severity: no rating to look up
    elif unique and offline:
        notes.append(
            "SEC-010: offline, so the official ratings of pip-audit advisories "
            "were not looked up; those findings show the check's default severity."
        )
    elif unique:
        with ThreadPoolExecutor(max_workers=8) as pool:
            ratings = dict(
                zip(unique, pool.map(_osv_rating, unique.values()), strict=True)
            )
        missing = sum(1 for r in ratings.values() if not r)
        if missing:
            notes.append(
                f"SEC-010: {missing} of {len(ratings)} pip-audit advisor"
                f"{'y' if len(ratings) == 1 else 'ies'} had no rating on osv.dev "
                "(unrated, or osv.dev unreachable)."
            )

    for rel, dep, vulns in hits:
        fixes = sorted({v for vuln in vulns for v in (vuln.get("fix_versions") or [])})
        ids_txt = ", ".join(v.get("id", "?") for v in vulns[:6])
        if len(vulns) > 6:
            ids_txt += f", +{len(vulns) - 6} more"
        rating = _advisory_severity(
            ratings.get(str(v.get("id") or ""), "") for v in vulns
        )
        f = _mk(
            cond,
            rel,
            None,
            f"{dep.get('name')}=={dep.get('version')}: {ids_txt}",
            f"{len(vulns)} known vulnerabilit{'y' if len(vulns) == 1 else 'ies'}"
            f"{' (' + rating.value + ')' if rating else ''}; "
            f"fixed in: {', '.join(fixes) or 'see advisory'}.",
        )
        _apply_rating(f, rating, cond)
        findings.append(f)
    if waived:
        notes.append(
            f"SEC-010: {waived} advisor{'y' if waived == 1 else 'ies'} waived by the repo's "
            "trivy-ignore.rego were not reported."
        )
    return findings, notes


def _npm_dev_paths(lock: Path) -> set[str]:
    """node_modules paths that package-lock.json marks as dev-only."""
    try:
        packages = json.loads(lock.read_text()).get("packages", {}) or {}
    except (OSError, ValueError):
        return set()
    return {
        p for p, meta in packages.items() if isinstance(meta, dict) and meta.get("dev")
    }


_SEVERITY_STEPS = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW]

# Advisory databases' own ratings onto the report's severity. A dependency CVE
# carries its official rating, not the check's fixed default: 79 outdated
# packages are not all HIGH. GitHub advisories say MODERATE; npm says moderate
# and info; trivy says UNKNOWN for an unrated advisory, which maps to nothing.
_ADVISORY_SEVERITY = {
    "critical": Severity.CRITICAL,
    "high": Severity.HIGH,
    "medium": Severity.MEDIUM,
    "moderate": Severity.MEDIUM,
    "low": Severity.LOW,
    "info": Severity.LOW,
    "negligible": Severity.LOW,
}
_UNRATED_NOTE = (
    " No advisory gives an official severity, so this check's default is shown."
)


def _advisory_severity(labels: Iterable[Any]) -> Severity | None:
    """The worst official rating among `labels`, or None when none is rated."""
    rated = [
        _ADVISORY_SEVERITY[str(label).lower()]
        for label in labels
        if str(label).lower() in _ADVISORY_SEVERITY
    ]
    return min(rated, key=lambda sev: sev.rank) if rated else None


def _apply_rating(f: Finding, rating: Severity | None, cond: Condition) -> None:
    """Give `f` its official rating, unless the policy pins this check's severity."""
    if cond.severity_overridden:
        return
    if rating is None:
        f.explanation += _UNRATED_NOTE
    else:
        f.severity = rating


_OSV_URL = "https://api.osv.dev/v1/vulns/{}"
_OSV_TIMEOUT_SECONDS = 10


@functools.cache
def _osv_record(vuln_id: str) -> dict[str, Any]:
    """One OSV record, {} when it can't be fetched."""
    url = _OSV_URL.format(urllib.parse.quote(vuln_id, safe=""))
    try:
        with urllib.request.urlopen(url, timeout=_OSV_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _osv_rating(vuln: dict[str, Any]) -> str:
    """GitHub's rating for one pip-audit advisory (pip-audit reports none).

    GHSA records on OSV carry it in database_specific.severity; a PYSEC record
    is followed to its GHSA alias. "" when no GitHub advisory rates it.
    """
    first = str(vuln.get("id") or "")
    ids = [first, *(str(a) for a in vuln.get("aliases") or [])]
    ghsa = [i for i in ids if i.startswith("GHSA-")]
    if not ghsa and first:
        ghsa = [
            str(a)
            for a in _osv_record(first).get("aliases") or []
            if str(a).startswith("GHSA-")
        ]
    for gid in ghsa:
        rating = (_osv_record(gid).get("database_specific") or {}).get("severity")
        if rating:
            return str(rating)
    return ""


def _lower(sev: Severity) -> Severity:
    i = _SEVERITY_STEPS.index(sev)
    return _SEVERITY_STEPS[min(i + 1, len(_SEVERITY_STEPS) - 1)]


def run_sca_npm(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """SEC-010 — JavaScript dependency vulnerabilities via `npm audit`.

    Runs against each package-lock.json from the lockfile alone (no
    node_modules, no install). Findings are advisory: the auto bump codemod
    only understands Python requirement files, so npm upgrades stay a manual
    (or `npm audit fix`) step.
    """
    root = Path(workspace)
    notes: list[str] = []
    findings: list[Finding] = []
    cond = taxonomy.get("SEC-010")
    if not cond:
        return findings, notes
    lockfiles = [
        p
        for p in root.rglob("package-lock.json")
        if "node_modules" not in p.parts
        and ".venv" not in p.parts
        and not is_ignored(root, p)
    ]
    if not lockfiles:
        return findings, notes
    if not shutil.which("npm"):
        notes.append(
            "SEC-010: package-lock.json present but npm is not installed — "
            "JavaScript dependency CVE scan skipped."
        )
        return findings, notes

    for lock in lockfiles:
        rel = lock.relative_to(root).as_posix()
        try:
            # npm audit exits non-zero when vulnerabilities exist; parse stdout
            # regardless of the exit code.
            proc = subprocess.run(
                ["npm", "audit", "--package-lock-only", "--json"],
                cwd=lock.parent,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            data = json.loads(proc.stdout or "{}")
            vulns = data.get("vulnerabilities", {}) or {}
            dev_paths = _npm_dev_paths(lock)
            for name, info in vulns.items():
                advisories = [
                    v for v in info.get("via", []) or [] if isinstance(v, dict)
                ]
                if not advisories:
                    continue  # transitive echo of another reported package
                titles = "; ".join(a.get("title", "") for a in advisories[:3])
                nodes = [n for n in info.get("nodes", []) or [] if isinstance(n, str)]
                dev_only = bool(nodes) and all(n in dev_paths for n in nodes)
                fix = info.get("fixAvailable")
                fix_txt = (
                    f"fix available via {fix['name']}@{fix['version']}"
                    if isinstance(fix, dict)
                    else (
                        "fix available via `npm audit fix`"
                        if fix
                        else "no fix released yet"
                    )
                )
                scope = " (dev-only, build-time)" if dev_only else ""
                f = _mk(
                    cond,
                    rel,
                    None,
                    f"{name}@{info.get('range', '?')}: {info.get('severity', '?')}{scope}",
                    f"Known npm vulnerability: {titles}; {fix_txt}."
                    + (
                        " Only reachable from devDependencies, so it runs at build "
                        "time, not in the shipped application."
                        if dev_only
                        else ""
                    ),
                )
                f.detector = "npm-audit"
                f.fix_type = "advisory"
                f.fix_strategy = None
                f.fix_risk = "none"
                _apply_rating(f, _advisory_severity([info.get("severity", "")]), cond)
                if dev_only:
                    f.severity = _lower(f.severity)
                findings.append(f)
        except (
            subprocess.TimeoutExpired,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as e:
            notes.append(f"SEC-010: npm audit failed on {rel}: {e}")
    return findings, notes


def _classify_semgrep(check_id: str) -> tuple[str, str] | None:
    """(condition id, confidence) for a semgrep rule, or None to drop it.

    Supply-chain hygiene rules (unpinned actions, missing dependency cooldowns)
    are hardening advice rather than injection risks, and `.audit.` rules are
    heuristics that need a human look before they count as confirmed.
    """
    cid = check_id.lower()
    if _SUPPLY_CHAIN_RULE.search(cid):
        return "SEC-014", "high"
    if "security" not in cid:
        return None
    if "logging" in cid and _CREDENTIAL_RULE.search(cid):
        return "SEC-004", "medium"
    if "non-literal-regexp" in cid or "redos" in cid:
        return "SEC-012", "low"
    return "SEC-011", ("medium" if ".audit." in cid else "high")


_RELEASE_AGE_RE = re.compile(r"^\s*min-release-age\s*=\s*(\d+)", re.MULTILINE)
_RECOMMENDED_RELEASE_AGE_DAYS = 7


def _release_age_wording(
    root: Path, rel: str, check_id: str, evidence: str, message: str
) -> tuple[str, str]:
    """A release-age setting that exists but is short is a partial gap; say
    the value instead of echoing the rule's 'missing' framing."""
    if "release-age" not in check_id or not rel.endswith(".npmrc"):
        return evidence, message
    try:
        m = _RELEASE_AGE_RE.search((root / rel).read_text(errors="ignore"))
    except OSError:
        return evidence, message
    if not m:
        return evidence, message
    days = int(m.group(1))
    return (
        (
            f"min-release-age set to {days} day(s) in {rel}; recommended "
            f"{_RECOMMENDED_RELEASE_AGE_DAYS} or more"
        ),
        (
            f"A minimum release age of {days} day(s) gives little time for a compromised "
            f"npm release to be pulled; raise it to {_RECOMMENDED_RELEASE_AGE_DAYS}+."
        ),
    )


def run_sast(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """Optional semgrep pass (auto rules), routed by rule family to SEC-011,
    SEC-004 or SEC-014. Supply-chain findings collapse to one per rule and file."""
    notes: list[str] = []
    findings: list[Finding] = []
    if not shutil.which("semgrep"):
        notes.append(
            "SEC-011: semgrep not installed — SAST pass skipped (LLM Layer-2 still runs)."
        )
        return findings, notes
    root = Path(workspace)
    grouped: dict[tuple[str, str], list[int]] = {}
    grouped_msg: dict[tuple[str, str], str] = {}
    dropped = 0
    try:
        proc = subprocess.run(
            ["semgrep", "--config", "auto", "--json", "--quiet", str(root)],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        data = json.loads(proc.stdout or "{}")
        for res in data.get("results", [])[:400]:
            check_id = res.get("check_id", "semgrep")
            routed = _classify_semgrep(check_id)
            if routed is None:
                dropped += 1
                continue
            cid, confidence = routed
            cond = taxonomy.get(cid)
            if not cond:
                continue
            path = Path(res.get("path", "")).as_posix()
            try:
                path = Path(path).resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
            # semgrep walks the repo itself; a saved gap report (inline JS in
            # the HTML one) is this skill's output, not the app's code.
            if is_generated_report(root / path):
                dropped += 1
                continue
            # Injection and credential-logging rules judge runtime code; IaC,
            # migrations, CI and tests are not where those sinks live.
            if cid != "SEC-014" and any(
                glob_match(path, g) for g in _NON_RUNTIME_SAST_PATHS
            ):
                dropped += 1
                continue
            line = (res.get("start") or {}).get("line")
            message = (res.get("extra") or {}).get("message", "semgrep finding")
            if cid == "SEC-014":
                grouped.setdefault((check_id, path), []).append(line or 0)
                grouped_msg[(check_id, path)] = message
                continue
            f = _mk(cond, path, line, check_id, message)
            f.confidence = confidence
            f.layer = 1
            f.detector = "semgrep"
            if ".audit." in check_id.lower():
                # Audit rules flag patterns (exec, formatted SQL) that are often
                # deliberate; they need a human look before counting as HIGH.
                f.severity = _lower(f.severity)
            findings.append(f)
        cond14 = taxonomy.get("SEC-014")
        if cond14:
            by_rule: dict[str, list[str]] = {}
            for check_id, path in sorted(grouped):
                by_rule.setdefault(check_id, []).append(path)
            for check_id, paths in by_rule.items():
                hits = sum(len(grouped[(check_id, p)]) for p in paths)
                shown = ", ".join(paths[:5])
                if len(paths) > 5:
                    shown += f", +{len(paths) - 5} more"
                evidence = (
                    f"{check_id.rsplit('.', 1)[-1]}: {hits} occurrence(s) in {shown}"
                )
                message = grouped_msg[(check_id, paths[0])]
                evidence, message = _release_age_wording(
                    root, paths[0], check_id, evidence, message
                )
                f = _mk(cond14, paths[0], None, evidence, message)
                f.detector = "semgrep"
                findings.append(f)
        if dropped:
            notes.append(
                f"SAST: {dropped} semgrep finding(s) not reported (style/correctness rules, "
                "or hits in test, IaC, migration and CI files)."
            )
    except Exception as e:  # noqa: BLE001
        notes.append(f"SEC-011: semgrep failed: {e}")
    return findings, notes


_TEST_GLOBS = [
    "**/test_*.py",
    "**/*_test.py",
    "**/tests/**",
    "**/*.spec.*",
    "**/*.test.*",
]
_CI_DIRS = [".github/workflows", ".harness", ".circleci", ".buildkite"]
_CI_FILES = [
    ".gitlab-ci.yml",
    "azure-pipelines.yml",
    "Jenkinsfile",
    "bitbucket-pipelines.yml",
    ".travis.yml",
]
_LINT_CONFIG_FILES = (
    "ruff.toml",
    ".ruff.toml",
    "mypy.ini",
    ".mypy.ini",
    ".flake8",
    ".pylintrc",
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.ts",
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    ".eslintrc.cjs",
    "biome.json",
)
_LINT_SECTION_RE = re.compile(
    r"^\[tool\.(ruff|mypy|pyright|flake8|pylint)", re.MULTILINE
)
_LINT_TOOL_RE = re.compile(
    r"\b(ruff|mypy|pyright|flake8|pylint|eslint|biome|tsc|golangci-lint|lint-check)\b"
)
_VULN_SCAN_RE = re.compile(
    r"trivy|grype|snyk|pip-audit|npm audit|osv-scanner|dependency-review|codeql|anchore",
    re.IGNORECASE,
)
_ACTION_MOVING_REF_RE = re.compile(
    r"^\s*-?\s*uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)@(main|master|latest)\s*$",
    re.MULTILINE,
)
_PY_MANIFESTS = ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile")
_PY_LOCKS = ("uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "requirements.lock")
_JS_LOCKS = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "bun.lock",
)
_SKIP_MANIFEST_DIRS = {"node_modules", ".venv", "venv", "dist", "build"}


def _read(p: Path) -> str:
    try:
        return p.read_text(errors="ignore")
    except OSError:
        return ""


def _automation_text(root: Path) -> str:
    """Everything that could invoke a tool: CI workflows, Taskfiles, Makefiles, scripts."""
    chunks: list[str] = []
    for d in _CI_DIRS:
        base = root / d
        if base.is_dir():
            for p in base.rglob("*"):
                if p.is_file() and p.suffix in (".yml", ".yaml"):
                    chunks.append(_read(p))
    for name in _CI_FILES:
        if (root / name).is_file():
            chunks.append(_read(root / name))
    for p in root.rglob("*"):
        if not p.is_file() or _SKIP_MANIFEST_DIRS & set(p.parts):
            continue
        if is_ignored(root, p):
            continue
        if p.name in (
            "Makefile",
            ".pre-commit-config.yaml",
            "package.json",
        ) or p.name.startswith(("Taskfile", "taskfile")):
            chunks.append(_read(p))
    return "\n".join(chunks)


def _manifest_dirs(root: Path, names: tuple[str, ...]) -> list[Path]:
    dirs: set[Path] = set()
    for p in root.rglob("*"):
        if (
            p.is_file()
            and p.name in names
            and not _SKIP_MANIFEST_DIRS & set(p.parts)
            and not is_ignored(root, p)
        ):
            dirs.add(p.parent)
    return sorted(dirs)


def check_presence(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """REL-001 (tests) and REL-002 (CI) presence checks."""
    root = Path(workspace)
    findings: list[Finding] = []
    notes: list[str] = []

    has_tests = any(
        glob_match(rel, g)
        for _p, rel in _iter_files(root, _DEF_EXCLUDE)
        for g in _TEST_GLOBS
    )
    if not has_tests:
        c = taxonomy.get("REL-001")
        if c:
            findings.append(
                _mk(
                    c,
                    None,
                    None,
                    "no test files found",
                    "No unit/integration tests detected anywhere in the repo.",
                )
            )

    ci_exists = any((root / d).is_dir() for d in _CI_DIRS) or any(
        (root / f).exists() for f in _CI_FILES
    )
    if not ci_exists:
        c = taxonomy.get("REL-002")
        if c:
            findings.append(
                _mk(
                    c,
                    None,
                    None,
                    "no CI configuration found",
                    "No CI/CD pipeline detected (.github/workflows, .harness, .gitlab-ci.yml, …).",
                )
            )
    return findings, notes


def check_engineering_baseline(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """The gates every DataRobot application template ships with: a lint/type-check
    gate (REL-005), lockfiles (REL-006), automated dependency updates (SEC-015),
    vulnerability scanning in CI (SEC-016), CODEOWNERS (ITA-006), and GitHub
    Actions pinned to something immutable (SEC-014)."""
    root = Path(workspace)
    findings: list[Finding] = []
    notes: list[str] = []

    py_dirs = _manifest_dirs(root, _PY_MANIFESTS)
    js_dirs = _manifest_dirs(root, ("package.json",))
    if not py_dirs and not js_dirs:
        notes.append(
            "Engineering baseline: no Python/JS manifests found, checks skipped."
        )
        return findings, notes
    automation = _automation_text(root)

    c = taxonomy.get("REL-005")
    if c:
        has_config = any(
            (d / name).is_file()
            for d in [root, *py_dirs, *js_dirs]
            for name in _LINT_CONFIG_FILES
        ) or any(_LINT_SECTION_RE.search(_read(d / "pyproject.toml")) for d in py_dirs)
        has_invocation = bool(_LINT_TOOL_RE.search(automation))
        if not (has_config and has_invocation):
            missing = []
            if not has_config:
                missing.append(
                    "no linter/type-checker configuration (ruff, mypy, eslint, …)"
                )
            if not has_invocation:
                missing.append("no CI workflow, Taskfile or Makefile that runs one")
            findings.append(
                _mk(
                    c,
                    None,
                    None,
                    "; ".join(missing),
                    "Code style and type errors are not caught before merge.",
                )
            )

    c = taxonomy.get("REL-006")
    if c:
        for d in py_dirs:
            pinned_reqs = any("==" in _read(p) for p in d.glob("requirements*.txt"))
            if not any((d / lock).is_file() for lock in _PY_LOCKS) and not pinned_reqs:
                rel = d.relative_to(root).as_posix() or "."
                findings.append(
                    _mk(
                        c,
                        f"{rel}/pyproject.toml"
                        if (d / "pyproject.toml").is_file()
                        else rel,
                        None,
                        "no uv.lock / poetry.lock / pinned requirements",
                        "Builds are not reproducible; a dependency release can change behaviour.",
                    )
                )
        for d in js_dirs:
            if not any((d / lock).is_file() for lock in _JS_LOCKS):
                rel = d.relative_to(root).as_posix() or "."
                findings.append(
                    _mk(
                        c,
                        f"{rel}/package.json",
                        None,
                        "no package-lock.json / yarn.lock / pnpm-lock.yaml",
                        "Builds are not reproducible; a dependency release can change behaviour.",
                    )
                )

    c = taxonomy.get("SEC-015")
    if c:
        has_updates = any(
            (root / f).is_file()
            for f in (
                ".github/dependabot.yml",
                ".github/dependabot.yaml",
                "renovate.json",
                "renovate.json5",
                ".renovaterc",
                ".renovaterc.json",
                ".github/renovate.json",
                ".github/renovate.json5",
            )
        )
        if not has_updates:
            findings.append(
                _mk(
                    c,
                    None,
                    None,
                    "no .github/dependabot.yml or renovate config",
                    "Vulnerable dependencies stay in place until someone notices.",
                )
            )

    c = taxonomy.get("SEC-016")
    if c:
        has_scan = (
            bool(_VULN_SCAN_RE.search(automation))
            or (root / "trivy-ignore.rego").is_file()
        )
        if not has_scan:
            findings.append(
                _mk(
                    c,
                    None,
                    None,
                    "no trivy / grype / pip-audit / npm audit / dependency-review step in CI",
                    "Known CVEs in dependencies or images are not caught automatically.",
                )
            )

    c = taxonomy.get("ITA-006")
    if c and not any(
        (root / f).is_file()
        for f in ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS")
    ):
        findings.append(
            _mk(
                c,
                None,
                None,
                "no CODEOWNERS file",
                "Nobody is automatically accountable for reviewing changes.",
            )
        )

    c = taxonomy.get("SEC-014")
    workflows = root / ".github" / "workflows"
    if c and workflows.is_dir():
        for wf in sorted(workflows.glob("*.y*ml")):
            moving = sorted(
                {
                    f"{m.group(1)}@{m.group(2)}"
                    for m in _ACTION_MOVING_REF_RE.finditer(_read(wf))
                }
            )
            if moving:
                f = _mk(
                    c,
                    wf.relative_to(root).as_posix(),
                    None,
                    "actions on a moving ref: " + ", ".join(moving),
                    "A branch or `latest` ref lets an upstream push change what runs in CI.",
                )
                f.detector = "action_pinning"
                findings.append(f)
    return findings, notes


def _mk(
    cond: Condition,
    file: str | None,
    line: int | None,
    evidence: str,
    explanation: str,
) -> Finding:
    return Finding(
        condition_id=cond.id,
        pillar=cond.pillar,
        severity=cond.severity,
        title=cond.title,
        file=file,
        line=line,
        evidence=evidence,
        explanation=explanation,
        remediation=cond.remediation,
        fix_type=cond.fix_type,
        fix_strategy=cond.fix_strategy,
        fix_risk=cond.fix_risk,
        layer=cond.layer,
        detector=cond.detector,
    )


# ---------------------------------------------------------------------------
# Optional binaries: trivy, gitleaks, hadolint. Each runs only when installed,
# honours the repo's own configuration, and is named in the notes when absent.
# ---------------------------------------------------------------------------


def _run_json(cmd: list[str], cwd: Path, timeout: int) -> Any:
    proc = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )
    if not proc.stdout.strip():
        raise RuntimeError(
            f"{cmd[0]} produced no output (exit {proc.returncode}): "
            f"{proc.stderr.strip()[-300:] or 'no stderr'}"
        )
    return json.loads(proc.stdout)


def trivy_findings(
    data: dict[str, Any], taxonomy: Taxonomy, deny_licenses: list[str]
) -> list[Finding]:
    """Route a `trivy fs --format json` report onto SEC-010 (vulnerabilities),
    SEC-002/003 (secrets), ITA-007 (misconfiguration) and ITA-004 (licenses)."""
    findings: list[Finding] = []
    c010, c002, c003 = (
        taxonomy.get("SEC-010"),
        taxonomy.get("SEC-002"),
        taxonomy.get("SEC-003"),
    )
    c007, c004 = taxonomy.get("ITA-007"), taxonomy.get("ITA-004")
    for res in data.get("Results") or []:
        target = str(res.get("Target") or "")
        by_pkg: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for v in res.get("Vulnerabilities") or []:
            by_pkg.setdefault(
                (v.get("PkgName", "?"), v.get("InstalledVersion", "?")), []
            ).append(v)
        for (pkg, ver), vulns in by_pkg.items():
            if not c010:
                break
            ids = ", ".join(v.get("VulnerabilityID", "?") for v in vulns[:6])
            if len(vulns) > 6:
                ids += f", +{len(vulns) - 6} more"
            fixes = sorted(
                {
                    fv.strip()
                    for v in vulns
                    for fv in str(v.get("FixedVersion") or "").split(",")
                    if fv.strip()
                }
            )
            rating = _advisory_severity(v.get("Severity", "") for v in vulns)
            worst = rating.value.upper() if rating else ""
            f = _mk(
                c010,
                target,
                None,
                f"{pkg}=={ver}: {ids}",
                f"{len(vulns)} known vulnerabilit{'y' if len(vulns) == 1 else 'ies'}"
                f"{' (' + worst.lower() + ')' if worst else ''}; fixed in: {', '.join(fixes) or 'see advisory'}.",
            )
            f.detector = "trivy"
            _apply_rating(f, rating, c010)
            findings.append(f)
        for sec in res.get("Secrets") or []:
            if _NOISE_PATH.search(target):
                continue
            cond = (
                c003
                if target.lower().endswith((".env", ".yaml", ".yml", ".json", ".toml"))
                or Path(target).name.startswith(".env")
                else c002
            )
            if not cond:
                continue
            f = _mk(
                cond,
                target,
                sec.get("StartLine"),
                f"{sec.get('RuleID', 'secret')}: {sec.get('Title', '')}".strip(": "),
                "Credential-shaped value detected by trivy's secret rules.",
            )
            f.detector = "trivy"
            findings.append(f)
        mis = res.get("Misconfigurations") or []
        if mis and c007:
            ids = ", ".join(sorted({m.get("ID", "?") for m in mis})[:8])
            rating = _advisory_severity(m.get("Severity", "") for m in mis)
            worst = rating.value.upper() if rating else ""
            first = mis[0]
            f = _mk(
                c007,
                target,
                (first.get("CauseMetadata") or {}).get("StartLine"),
                f"{len(mis)} trivy misconfiguration(s): {ids}",
                "; ".join(f"{m.get('ID')}: {m.get('Title')}" for m in mis[:4])
                + (f" (worst: {worst.lower()})" if worst else ""),
            )
            f.detector = "trivy_misconfig"
            _apply_rating(f, rating, c007)
            findings.append(f)
        if c004 and deny_licenses:
            for lic in res.get("Licenses") or []:
                name = str(lic.get("Name") or "")
                if any(fnmatch.fnmatch(name, pat) for pat in deny_licenses):
                    f = _mk(
                        c004,
                        target,
                        None,
                        f"{lic.get('PkgName', '?')}: {name}",
                        f"Dependency {lic.get('PkgName')} is licensed {name}, which the policy denies.",
                    )
                    f.detector = "trivy"
                    findings.append(f)
    return findings


def _trivy_db_present() -> bool:
    """trivy keeps its DB under its cache dir; without it every scan first downloads."""
    for base in (
        os.environ.get("TRIVY_CACHE_DIR"),
        Path.home() / "Library" / "Caches" / "trivy",
        Path.home() / ".cache" / "trivy",
    ):
        if base and (Path(base) / "db" / "trivy.db").is_file():
            return True
    return False


# trivy matches skip patterns against the path from the scan root, so a bare
# name only skips a top-level directory; the ** form covers nested venvs.
_TRIVY_SKIP_DIRS = ",".join(
    f"{d},**/{d}" for d in (".venv", "venv", "node_modules", "dist", "build")
)


def _trivy_skip_args(root: Path) -> list[str]:
    ignored = git_ignore(root)
    args = ["--skip-dirs", ",".join([_TRIVY_SKIP_DIRS, *ignored.dirs])]
    if ignored.files:
        args += ["--skip-files", ",".join(sorted(ignored.files))]
    return args


def run_trivy(
    workspace: str | Path, taxonomy: Taxonomy, policy: dict[str, Any] | None = None
) -> tuple[list[Finding], list[str], bool]:
    """Filesystem scan with trivy when installed. Returns (findings, notes, ran)."""
    root = Path(workspace)
    notes: list[str] = []
    if not shutil.which("trivy"):
        notes.append(
            "No IaC-misconfiguration or dependency-license scanner detected, so those checks were not run (trivy is the supported one); dependency CVEs came from pip-audit/npm audit."
        )
        return [], notes, False
    # The vulnerability DB is a one-off download that can stall for minutes on a
    # restricted network; fetch it under a short deadline so a failure falls back
    # to pip-audit quickly instead of blocking the whole run.
    if not _trivy_db_present():
        try:
            pre = subprocess.run(
                ["trivy", "image", "--download-db-only", "--quiet"],
                capture_output=True,
                text=True,
                timeout=150,
                check=False,
            )
            if pre.returncode != 0:
                raise RuntimeError(pre.stderr.strip()[-300:] or "download failed")
        except (subprocess.TimeoutExpired, OSError, RuntimeError) as e:
            notes.append(
                "trivy could not download its vulnerability DB within 150s "
                f"({brief_error(e)}); falling back to pip-audit/npm audit. Run "
                "`trivy image --download-db-only` once on a network that can reach "
                "ghcr.io or mirror.gcr.io."
            )
            return [], notes, False
    cmd = [
        "trivy",
        "fs",
        "--scanners",
        "vuln,secret,misconfig,license",
        "--format",
        "json",
        "--quiet",
        "--skip-db-update",
        *_trivy_skip_args(root),
    ]
    rego = root / "trivy-ignore.rego"
    if rego.is_file():
        cmd += ["--ignore-policy", str(rego)]
    cmd.append(str(root))
    deny = ((policy or {}).get("it_admin", {}).get("licenses", {}) or {}).get(
        "deny"
    ) or []
    try:
        data = _run_json(cmd, root, timeout=900)
    except Exception as e:  # noqa: BLE001
        notes.append(f"trivy failed: {brief_error(e)}")
        return [], notes, False
    findings = trivy_findings(data, taxonomy, list(deny))
    if rego.is_file():
        notes.append("trivy honoured the repo's trivy-ignore.rego waivers.")
    return findings, notes, True


_LEAK_KEY_RE = re.compile(r"^[\s\"'`]*([A-Za-z_][A-Za-z0-9_.\-]{1,63})[\s\"'`]*[=:]")


def leaked_key(item: dict[str, Any]) -> str | None:
    """Variable name in front of a redacted gitleaks match; never reads the secret."""
    match = str(item.get("Match") or "")
    secret = str(item.get("Secret") or "")
    if secret and secret in match:
        match = match.replace(secret, "REDACTED")
    m = _LEAK_KEY_RE.match(match)
    return m.group(1) if m else None


def _leak_summary(hits: list[dict[str, Any]], rule: str, limit: int = 4) -> str:
    lines_by_key: dict[str, set[int]] = {}
    for h in sorted(hits, key=lambda h: h.get("StartLine") or 0):
        lines = lines_by_key.setdefault(leaked_key(h) or f"{rule} block", set())
        if isinstance(h.get("StartLine"), int):
            lines.add(h["StartLine"])
    parts: list[str] = []
    for key, lines in list(lines_by_key.items())[:limit]:
        if lines:
            label = "line" if len(lines) == 1 else "lines"
            parts.append(f"{key} ({label} {', '.join(map(str, sorted(lines)))})")
        else:
            parts.append(key)
    if len(lines_by_key) > limit:
        parts.append(f"+{len(lines_by_key) - limit} more")
    return ", ".join(parts)


def gitleaks_findings(items: list[dict[str, Any]], taxonomy: Taxonomy) -> list[Finding]:
    """One SEC-005 finding per (rule, file) naming the leaked keys, lines and commits."""
    cond = taxonomy.get("SEC-005")
    if not cond:
        return []
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        grouped.setdefault(
            (str(it.get("RuleID", "secret")), str(it.get("File", ""))), []
        ).append(it)
    out: list[Finding] = []
    for (rule, file), hits in sorted(grouped.items()):
        commits = sorted(
            {str(h.get("Commit", ""))[:8] for h in hits if h.get("Commit")}
        )
        commit_note = ""
        if commits:
            shown = ", ".join(commits[:3]) + (", ..." if len(commits) > 3 else "")
            commit_note = f" in {len(commits)} commit(s) ({shown})"
        f = _mk(
            cond,
            file,
            hits[0].get("StartLine"),
            _leak_summary(hits, rule) + commit_note,
            str(
                hits[0].get("Description") or "Credential-shaped value in git history."
            ),
        )
        f.detector = "gitleaks"
        out.append(f)
    return out


def run_gitleaks(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """Scan git history for secrets when gitleaks is installed."""
    root = Path(workspace)
    notes: list[str] = []
    if not shutil.which("gitleaks"):
        notes.append(
            "No git-history secret scanner detected, so only the working tree was scanned for secrets (gitleaks is the supported one)."
        )
        return [], notes
    if not (root / ".git").exists():
        notes.append("gitleaks skipped: not a git checkout.")
        return [], notes
    report = Path(tempfile.mkdtemp(prefix="gap-gitleaks-")) / "report.json"
    cmd = [
        "gitleaks",
        "detect",
        "--source",
        str(root),
        "--report-format",
        "json",
        "--report-path",
        str(report),
        "--no-banner",
        "--exit-code",
        "0",
        "--redact",
    ]
    for cfg in (".gitleaks.toml", "gitleaks.toml"):
        if (root / cfg).is_file():
            cmd += ["--config", str(root / cfg)]
            break
    try:
        subprocess.run(
            cmd, cwd=root, capture_output=True, text=True, timeout=600, check=False
        )
        items = json.loads(report.read_text() or "[]") if report.exists() else []
    except Exception as e:  # noqa: BLE001
        notes.append(f"gitleaks failed: {brief_error(e)}")
        return [], notes
    return gitleaks_findings(items if isinstance(items, list) else [], taxonomy), notes


def hadolint_findings(
    items: list[dict[str, Any]], taxonomy: Taxonomy, root: Path
) -> list[Finding]:
    """One ITA-007 finding per Dockerfile listing the hadolint rule codes."""
    cond = taxonomy.get("ITA-007")
    if not cond:
        return []
    by_file: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_file.setdefault(str(it.get("file", "")), []).append(it)
    out: list[Finding] = []
    for file, hits in sorted(by_file.items()):
        try:
            rel = Path(file).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = file
        codes = sorted({str(h.get("code", "?")) for h in hits})
        worst = max(
            (str(h.get("level", "")).upper() for h in hits),
            key=lambda x: {"ERROR": 3, "WARNING": 2, "INFO": 1, "STYLE": 0}.get(x, 0),
            default="",
        )
        f = _mk(
            cond,
            rel,
            hits[0].get("line"),
            f"{len(hits)} hadolint finding(s): {', '.join(codes[:8])}",
            "; ".join(f"{h.get('code')}: {h.get('message')}" for h in hits[:4])
            + (f" (worst: {worst.lower()})" if worst else ""),
        )
        f.detector = "hadolint"
        out.append(f)
    return out


def run_hadolint(
    workspace: str | Path, taxonomy: Taxonomy
) -> tuple[list[Finding], list[str]]:
    """Lint every Dockerfile with hadolint when installed and Dockerfiles exist."""
    root = Path(workspace)
    notes: list[str] = []
    dockerfiles = [
        p
        for p in root.rglob("*")
        if p.is_file()
        and (p.name.startswith("Dockerfile") or p.suffix.lower() == ".dockerfile")
        and not _SKIP_MANIFEST_DIRS & set(p.parts)
        and not is_ignored(root, p)
    ]
    if not dockerfiles:
        return [], notes
    if not shutil.which("hadolint"):
        notes.append(
            f"No Dockerfile linter detected, so {len(dockerfiles)} Dockerfile(s) were not linted (hadolint is the supported one)."
        )
        return [], notes
    cmd = ["hadolint", "--format", "json", "--no-fail"]
    for cfg in (".hadolint.yaml", ".hadolint.yml"):
        if (root / cfg).is_file():
            cmd += ["--config", str(root / cfg)]
            break
    cmd += [str(p) for p in dockerfiles]
    try:
        proc = subprocess.run(
            cmd, cwd=root, capture_output=True, text=True, timeout=300, check=False
        )
        items = json.loads(proc.stdout or "[]")
    except Exception as e:  # noqa: BLE001
        notes.append(f"hadolint failed: {brief_error(e)}")
        return [], notes
    return hadolint_findings(
        items if isinstance(items, list) else [], taxonomy, root
    ), notes


def run_layer1(
    workspace: str | Path,
    taxonomy: Taxonomy,
    exclude: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
    policy: dict[str, Any] | None = None,
    offline: bool = False,
) -> tuple[list[Finding], list[str]]:
    def _tick(msg: str) -> None:
        if progress:
            progress(msg)

    findings: list[Finding] = []
    notes: list[str] = []
    _tick("Layer 1: secret scan…")
    f, n = run_secret_scan(workspace, taxonomy, exclude)
    findings += f
    notes += n
    _tick("Layer 1: trivy (vulnerabilities, secrets, misconfiguration, licenses)…")
    f, n, trivy_ran = run_trivy(workspace, taxonomy, policy)
    findings += f
    notes += n
    # trivy already covered dependency CVEs; pip-audit and npm audit are the fallback.
    sca_steps = (
        ()
        if trivy_ran
        else (
            (
                "dependency CVEs (pip-audit)",
                functools.partial(run_sca, offline=offline),
            ),
            ("npm dependency CVEs (npm audit)", run_sca_npm),
        )
    )
    for label, fn in (
        *sca_steps,
        ("secrets in git history (gitleaks)", run_gitleaks),
        ("Dockerfile lint (hadolint)", run_hadolint),
        ("SAST (semgrep)", run_sast),
        ("tests/CI presence", check_presence),
        ("engineering baseline", check_engineering_baseline),
    ):
        _tick(f"Layer 1: {label}…")
        f, n = fn(workspace, taxonomy)
        findings += f
        notes += n
    return findings, notes
