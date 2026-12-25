#!/usr/bin/env python3
"""Regression guard: ensure heavy GitHub Actions jobs run off GitHub-hosted runners
and all self-hosted pull_request jobs in this PUBLIC repo enforce a fail-closed fork-PR guard.
"""

from __future__ import annotations

import pathlib
import re
import sys
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

FORBIDDEN_TRIGGERS = {"pull_request_target", "workflow_run"}
HOSTED_RUNNER_RE = re.compile(r"\b(?:ubuntu|macos|windows)-[A-Za-z0-9._-]+\b", re.IGNORECASE)
EXPECTED_CI_RUNNER_EXPR = 'fromJSON(vars.CI_RUNNER || \'["self-hosted","linux"]\')'
REQUIRED_FORK_GUARD_SUBSTR = "github.event.pull_request.head.repo.full_name == github.repository"
REQUIRED_NON_PR_GUARD_SUBSTR = "github.event_name != 'pull_request'"

# Strictly lightweight publish-only jobs permitted on GitHub-hosted runners
# (must perform zero checkout, build, lint, or test work).
ALLOWLISTED_LIGHT_JOBS: dict[tuple[str, str], str] = {
    (
        "publish.yml",
        "publish",
    ): "Lightweight publish-only job: downloads pre-built tarball artifact and runs npm publish --ignore-scripts (OIDC); zero checkout/build/test.",
}

HEAVY_STEP_PATTERNS = (
    re.compile(r"actions/checkout", re.IGNORECASE),
    re.compile(r"\bpnpm\s+(?:install|check|test|build)\b", re.IGNORECASE),
    re.compile(r"\bnpm\s+(?:ci|install|test|run\s+(?:build|test|check|lint))\b", re.IGNORECASE),
    re.compile(r"\bvitest\b", re.IGNORECASE),
    re.compile(r"\btsc\b", re.IGNORECASE),
)


def extract_triggers(workflow: dict[str, Any]) -> set[str]:
    """Extract trigger names, handling PyYAML's YAML 1.1 parsing of 'on' as True."""
    raw_on = workflow.get("on", workflow.get(True))
    if isinstance(raw_on, str):
        return {raw_on}
    if isinstance(raw_on, list):
        return {str(item) for item in raw_on}
    if isinstance(raw_on, dict):
        return {str(key) for key in raw_on.keys()}
    return set()


def runs_on_strings(runs_on: Any) -> list[str]:
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(item) for item in runs_on]
    if isinstance(runs_on, dict):
        values: list[str] = []
        for value in runs_on.values():
            values.extend(runs_on_strings(value))
        return values
    return []


def uses_self_hosted_or_ci_runner(runs_on: Any) -> bool:
    combined = " ".join(runs_on_strings(runs_on))
    return "vars.CI_RUNNER" in combined or "self-hosted" in combined


def uses_hosted_runner(runs_on: Any) -> list[str]:
    matches: list[str] = []
    for entry in runs_on_strings(runs_on):
        matches.extend(HOSTED_RUNNER_RE.findall(entry))
    return matches


def check_light_job_has_no_heavy_steps(
    workflow_name: str, job_id: str, job: dict[str, Any], errors: list[str]
) -> None:
    steps = job.get("steps") or []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        uses = str(step.get("uses") or "")
        run = str(step.get("run") or "")
        # Allow `npm install -g 'npm@^11.5.1'` for npm OIDC trusted publishing CLI upgrade
        sanitized_run = re.sub(r"npm\s+install\s+-g\s+'?npm@[^'\s]+'?", "", run)
        for pattern in HEAVY_STEP_PATTERNS:
            if pattern.search(uses) or pattern.search(sanitized_run):
                errors.append(
                    f"{workflow_name}:{job_id}: allowlisted light job step #{idx + 1} "
                    f"matches forbidden heavy pattern {pattern.pattern!r}"
                )


def main() -> int:
    if not WORKFLOWS_DIR.is_dir():
        print(f"FAIL: workflows directory not found: {WORKFLOWS_DIR}", file=sys.stderr)
        return 1

    workflow_files = sorted(
        list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml"))
    )
    if not workflow_files:
        print(f"FAIL: no workflow files found in {WORKFLOWS_DIR}", file=sys.stderr)
        return 1

    errors: list[str] = []
    checked_jobs = 0
    seen_allowlisted: set[tuple[str, str]] = set()

    for wf_path in workflow_files:
        wf_name = wf_path.name
        try:
            data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            errors.append(f"{wf_name}: invalid YAML: {exc}")
            continue

        if not isinstance(data, dict):
            errors.append(f"{wf_name}: workflow root must be a YAML mapping")
            continue

        triggers = extract_triggers(data)
        if not triggers:
            errors.append(f"{wf_name}: missing or empty 'on' triggers")

        bad_triggers = triggers & FORBIDDEN_TRIGGERS
        if bad_triggers:
            errors.append(
                f"{wf_name}: forbidden workflow trigger(s) found: {sorted(bad_triggers)}"
            )

        jobs = data.get("jobs")
        if not isinstance(jobs, dict) or not jobs:
            errors.append(f"{wf_name}: missing or empty 'jobs' mapping")
            continue

        has_pull_request = "pull_request" in triggers

        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                errors.append(f"{wf_name}:{job_id}: job definition must be a mapping")
                continue

            checked_jobs += 1
            runs_on = job.get("runs-on")
            if runs_on is None:
                # Reusable workflow call (`uses:`) has no runs-on; flag only if not a reusable workflow
                if "uses" not in job:
                    errors.append(f"{wf_name}:{job_id}: missing 'runs-on'")
                continue

            key = (wf_name, str(job_id))
            hosted_matches = uses_hosted_runner(runs_on)

            if key in ALLOWLISTED_LIGHT_JOBS:
                seen_allowlisted.add(key)
                check_light_job_has_no_heavy_steps(wf_name, str(job_id), job, errors)
            else:
                if hosted_matches:
                    errors.append(
                        f"{wf_name}:{job_id}: unallowlisted GitHub-hosted runner(s) "
                        f"{hosted_matches} in runs-on={runs_on!r}"
                    )
                if not any(EXPECTED_CI_RUNNER_EXPR in s for s in runs_on_strings(runs_on)):
                    errors.append(
                        f"{wf_name}:{job_id}: non-allowlisted job must use "
                        f"${{{{ {EXPECTED_CI_RUNNER_EXPR} }}}}, got runs-on={runs_on!r}"
                    )

            if has_pull_request and uses_self_hosted_or_ci_runner(runs_on):
                job_if = job.get("if")
                if not isinstance(job_if, str) or not job_if.strip():
                    errors.append(
                        f"{wf_name}:{job_id}: self-hosted pull_request job missing fail-closed fork-PR guard 'if:'"
                    )
                else:
                    if REQUIRED_FORK_GUARD_SUBSTR not in job_if:
                        errors.append(
                            f"{wf_name}:{job_id}: 'if:' missing required fork-PR guard "
                            f"{REQUIRED_FORK_GUARD_SUBSTR!r} (got: {job_if!r})"
                        )
                    if len(triggers) > 1 and REQUIRED_NON_PR_GUARD_SUBSTR not in job_if:
                        errors.append(
                            f"{wf_name}:{job_id}: multi-trigger pull_request job 'if:' missing "
                            f"{REQUIRED_NON_PR_GUARD_SUBSTR!r} (got: {job_if!r})"
                        )

    stale_allowlist = set(ALLOWLISTED_LIGHT_JOBS.keys()) - seen_allowlisted
    if stale_allowlist:
        errors.append(f"Stale allowlist entries not found in workflows: {sorted(stale_allowlist)}")

    if errors:
        print("FAIL: GHA hosted-off regression check failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        f"PASS: checked {len(workflow_files)} workflow(s), {checked_jobs} job(s); "
        f"0 forbidden triggers, 0 unallowlisted hosted runners, "
        f"all self-hosted pull_request jobs guarded."
    )
    if ALLOWLISTED_LIGHT_JOBS:
        for (wf, job_id), reason in sorted(ALLOWLISTED_LIGHT_JOBS.items()):
            print(f"  allowlisted light job: {wf}:{job_id} — {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
