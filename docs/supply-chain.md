# Software supply chain

CaloGraph treats dependency resolution, container construction, publication,
and retention as one auditable pipeline. The workflow is intentionally split
between untrusted change validation and trusted publication.

## Dependency and source controls

- Every third-party GitHub Action is pinned to a full commit SHA.
- Dockerfile and CI base images retain a readable version tag and are pinned to
  an immutable manifest digest. Operational Compose deliberately tracks the
  explicit `postgres:18.6-alpine` patch tag so compatible image rebuilds can be
  consumed without editing the file.
- `npm ci` is followed by both production-only and complete dependency audits.
- `pip-audit` checks an exported production lock set and the complete
  development environment.
- Gitleaks scans every pushed or proposed Git change; the complete existing
  history was separately baseline-scanned when F-10 was introduced.
- Dependabot checks GitHub Actions, Docker digests, npm, and Python dependencies
  every week. Its pull requests still have to pass the complete CI pipeline.

`.gitleaksignore` contains exact historical fingerprints for inert test/documentation
placeholders and the public upstream YAZIO mobile-client default. It does not
suppress a rule, file, path, or future occurrence. The client default also appears
in the public `yazio-sdk` v0.4.0 `OAuthTokenRequest` model; it is unrelated to
personal provider credentials or CaloGraph installation secrets. Per-user YAZIO
credentials remain required and must never be logged.

The `brace-expansion` override in `frontend/package.json` is deliberate. It
forces all development-only callers onto the patched 5.1.6 release for
CVE-2026-14257 without accepting the unrelated breaking changes proposed by a
forced general audit rewrite.

The `postcss-selector-parser` override pins development tooling to 7.1.8,
which fixes CVE-2026-144684 / GHSA-67xj-gfww-g738. Earlier 7.1.x pins,
including 7.1.6, remain affected by the selector-parsing CPU exhaustion issue.

The `minimatch` and `glob` overrides resolve 11.0.26 and 15.0.14 for
development tooling. These versions address the newly reported glob-pattern
CPU/memory and ignore-handling advisories, including CVE-2026-162207 /
GHSA-p9q2-3w37-w9wr. The associated `brace-expansion`,
`@isaacs/nonrecursive-glob-match`, and `path-scurry` dependencies are updated
with them. They are development-only dependencies; the audit thresholds remain
unchanged.

The backend now uses the official Python 3.15 Alpine 3.23 image. During the
earlier F-10 comparison of the Python 3.14 baseline, the contemporaneous Debian
slim image produced 23 high or critical OS findings with no available fixed
package version; the Python 3.14 Alpine variant passed the same strict Trivy
gate without suppressions and passed the then-current integration checks.
Current runtime images are independently subject to the strict CI Trivy gate.

## Image validation and publication

Pull requests and pushes to `main` receive only read access in the quality
jobs. GitHub builds both runtime targets locally, scans the OS and application
packages with Trivy, emits SPDX JSON SBOMs, and then runs browser and
production-smoke tests against those exact prebuilt images.

Only a successful push to `main` starts the separate publication job with
package and attestation permissions. Releases are started manually through the
trusted `workflow_dispatch` workflow from `main`. Release versions must exactly
match the backend, frontend, and changelog versions. Main CI builds and tests
the candidate once; the release workflow only accepts that successful Main-CI
run and its attested immutable digests before promoting them. It does not
rebuild or retest release images.

Published names and tags are:

- `ghcr.io/tarantila/calograph-backend:sha-COMMIT`
- `ghcr.io/tarantila/calograph-frontend:sha-COMMIT`
- `ghcr.io/tarantila/calograph-backup-agent:sha-COMMIT`
- `edge` for the current successful `main` images
- the exact `vX.Y.Z` tag plus `latest` for a successful release
The workflow first publishes a run-scoped staging tag and then creates or
reuses the immutable `sha-COMMIT` tag only when the digests match exactly.
GitHub's Sigstore-backed artifact attestation service then signs build
provenance and the SPDX SBOM for those image digests. Only after every required
attestation succeeds does the workflow promote the exact same local image to
`edge`, or to the release tag and `latest`. A failed attestation therefore
cannot move a mutable deployment tag. The SBOM files are also retained as
workflow artifacts.
GitHub does not offer artifact attestations to private repositories owned by a
personal account. The workflow therefore keeps private pre-publication `main`
pushes green, retains their SBOM artifacts, and skips only the attestation
steps. It refuses to publish a release tag while the repository is private.
After the repository becomes public, the same attestation steps activate
automatically. A release commit published while private must pass a new `main`
CI run after visibility change before the release workflow is dispatched;
earlier private images have no qualifying attestations. Start the manual
release only after that successful rerun so release and `latest` receive
provenance and SBOM attestations.

## Release attribution

Release metadata is generated automatically by the manual release workflow.
Visible GitHub attribution for newly created annotated release tags and GitHub
releases uses the repository secret `CALOGRAPH_RELEASE_TOKEN`. It is a
repository-specific fine-grained personal access token with the minimum
required repository permission `Contents: Read and write`.

`GITHUB_TOKEN` remains responsible for checkout, Main-CI and supply-chain
read checks, attestations, GHCR login, and image promotion. The release secret
is used only to create the annotated tag and GitHub release. A missing release
secret, or one not belonging to `tarantila`, fails the workflow before any
mutation. Rotate the secret before expiry; neither its value nor token ID is
documented.
Repository hardening should additionally protect `v*` tags with a ruleset that
restricts updates and deletions. This is not a release-workflow trust-boundary
requirement after the release flow was changed to `workflow_dispatch`, because
the workflow is accepted only from `refs/heads/main`. Protecting `main` with
required checks is also recommended so the trusted release scripts remain
reviewed and stable. GitHub Repository/Organization Immutable Releases must
remain enabled; the release workflow verifies `.immutable == true` for existing
and newly created releases. Neither repository rule is changed automatically.

Verify a published image with the GitHub CLI:

```bash
gh attestation verify \
  oci://ghcr.io/tarantila/calograph-backend:vX.Y.Z \
  --repo tarantila/CaloGraph
gh attestation verify \
  oci://ghcr.io/tarantila/calograph-backup-agent:vX.Y.Z \
  --repo tarantila/CaloGraph
```

## Running release images

Compose defaults to the public `latest` image repositories, including the
production environment template. For a reproducible deployment, set a reviewed
release tag in `.env`:

```dotenv
CALOGRAPH_VERSION=vX.Y.Z
```

Then pull and start without allowing a local source rebuild:

```bash
# For an existing installation, use scripts/update-containers.sh for scheduler migration.
docker compose pull backend frontend
docker compose up -d --no-build --wait backend frontend
```

The backend image also contains the lifespan-owned provider schedulers.

The first GHCR publication creates private packages. Before documenting an
anonymous installation, make `calograph-backend`, `calograph-frontend`, and
`calograph-backup-agent` public in their package settings. Repository visibility
and package visibility are separate controls.

## GHCR retention

The weekly cleanup workflow uses a seven-day retention window for temporary
container versions and OCI metadata.

- Exact stable tags matching `vX.Y.Z`, and the mutable `latest` and `edge` tags,
  are protected indefinitely.
- Any package version sharing one of those protected digests is also protected,
  including its `sha-` and `run-` tags.
- Untagged OCI referrers are inspected before deletion. Referrers whose
  `subject.digest` points at a protected digest remain protected.
- Tagged non-release versions, untagged non-referrer versions, and referrers for
  unprotected subjects are deletion candidates once they are older than seven
  days.
- Package versions are deleted before their stored GitHub artifact attestations
  are deleted by subject digest. A missing attestation is tolerated.
- If an untagged manifest cannot be inspected safely, cleanup skips it instead
  of guessing.
- Manual dispatch defaults to `dry_run=true`; scheduled runs perform the actual
  deletion.

Cleanup, main-branch publication, and release promotion share the
`container-image-promotions` concurrency group, so a retention decision cannot
race publication or release-tag promotion.
