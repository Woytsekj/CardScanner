# Security scanning in CI

| Check | Where | Runs on | Blocks merge? |
| --- | --- | --- | --- |
| **CodeQL** (Python, JavaScript/TypeScript, GitHub Actions) | GitHub code-scanning *default setup* (Settings → Code security) | pull requests, `main`, schedule | When required by branch protection |
| **pip-audit** | `.github/workflows/security.yml` | pull requests, `main`, weekly | Yes, on any known advisory for `requirements.txt` that has no active exception |
| **Trivy** image scan | `.github/workflows/web-docker-test.yml` | pull requests, `main` | Yes, on any HIGH/CRITICAL OS or library vulnerability **that has a fix available** and no active exception |
| **Dependabot** | `.github/dependabot.yml` | weekly | Opens PRs for Python packages, both Dockerfiles' base images, and GitHub Actions |

To make these *enforced*, a repository admin should mark **Web Docker Build and Test**, **pip-audit**, and **CodeQL** as required status checks on `main`.

## Policy choices

- **Fix availability.** Trivy runs with `--ignore-unfixed`: a vulnerability with no released fix cannot be acted on, so it does not fail the build. It reappears automatically once a fix exists. Review the full list periodically with `docker run ... trivy image --severity HIGH,CRITICAL <image>` (without the flag).
- **Least privilege.** Workflows default to `contents: read`. The only write permission is the release-publishing job in `scanner-appimage.yml`, which runs only on pushes to `main`.
- **Untrusted pull requests.** Workflows use `pull_request` (never `pull_request_target`), so fork PRs get a read-only token and no secrets. None of the scanning jobs need a secret.
- **Pinned actions.** Third-party and first-party actions are pinned to full commit SHAs with the version in a trailing comment. Dependabot updates both together. The Trivy image and `pip-audit` are pinned to exact versions.

## Exceptions (time-limited, never silent)

Exceptions live in `.github/security-exceptions.json` and are reviewed like code. Each entry needs:

| Field | Meaning |
| --- | --- |
| `id` | CVE/GHSA/PYSEC id exactly as the tool reports it |
| `tool` | `trivy` or `pip-audit` |
| `owner` | GitHub username responsible for resolving it |
| `justification` | Why it is safe or unavoidable for now (reachability, mitigations, link to upstream issue) |
| `review_by` | `YYYY-MM-DD`, at most **90 days** ahead |

```json
{
  "id": "CVE-2099-12345",
  "tool": "trivy",
  "owner": "maintainer-username",
  "justification": "Affects only the XYZ code path, which CardScanner does not use. Upstream fix tracked in <issue link>.",
  "review_by": "2026-09-30"
}
```

After `review_by`, CI **fails** with a message naming the entry (Trivy also stops honouring it). The owner must then either fix the finding or open a PR renewing the entry with a fresh justification and date; renewals are visible in review. The checker (`.github/scripts/check_security_exceptions.py`) is unit-tested in `tests/test_security_exceptions.py`.

## Triage workflow for maintainers

1. **Read the finding**: package, installed version, fixed version, severity, and whether CardScanner calls the affected code.
2. **Prefer fixing**: merge the Dependabot PR, or bump the pin in `requirements.txt` / the base image in the `Dockerfile`, then rebuild. For an OS-package finding, `docker build --pull` usually picks up the patched base image.
3. **If no safe fix yet**: for Python, check whether the vulnerable feature is used; if you must wait, add an exception with an owner and a near review date. Prefer 30 days over 90.
4. **If it looks like a false positive**: confirm against the advisory, then add an exception whose justification explains why; do not just widen a version range.
5. **Exploitable in a deployed install?** Treat as a security incident per `SECURITY.md`: patch first, then tell users to `git pull` and `docker compose up -d --build`.
6. **Close the loop**: remove the exception in the same PR that fixes the finding.

## Running the checks locally

```
python -m pip install pip-audit==2.9.0
python .github/scripts/run_pip_audit.py
python .github/scripts/check_security_exceptions.py
```
