# Perch for Home Assistant releases

`main` tracks production. Check the GitHub release offered by HACS for the live
version. During the transition, 0.1.2 is live and 0.2.0 on `main` is unreleased.
Test a downgrade from 0.2.0 to the previous good version before publishing 0.2.0.

## Prepare changes

Branch from the latest `release`. Maintainers squash ordinary pull requests into
`release`. Weekly Dependabot updates target `release` once the configuration
reaches `main`. Until then, retarget them by hand. Security updates still open
against `main`. Triage them and follow the ordinary or urgent route below.

Use MAJOR.MINOR.PATCH. Raise the major number if users must act or something
they use stops working, minor for features and patch for fixes only. Never reuse
a published number. Set the final number in both `custom_components/perch/manifest.json`
and `COMPANION_VERSION` in `custom_components/perch/const.py` for testing.
Update [the changelog](../CHANGELOG.md) in the same pull request.

## Freeze and check

1. Check that `main` is an ancestor of `release`. If not, branch from `release`,
   merge `main` there, resolve conflicts and return by pull request with a merge
   commit. Carry patches back the same way. Never use `main` as the source branch.
2. First finish steps 1 to 3 of the [release checklist](#release-checklist):
   version, changelog and guides. Only then freeze `release`, pause automated
   updates and open one pull request from `release` into `main`. Nothing else
   merges into `release` during the freeze, so do not edit the guides after it.
3. Identify the candidate by version and full commit SHA. Only publish a public
   `X.Y.Z-rc.N` pre-release if outside testers need it and a maintainer approves.
   Someone other than the author reviews the change, the exact candidate is
   tested, and the guides, changelog and versions are checked. The candidate is
   then marked Ready or Hold, together with its rollback plan. A changed commit
   needs review of the difference, a fresh build, fresh tests and a new Ready.

A documents-only security correction may go straight to `main` by a one-off pull
request that changes only documents, is reviewed by a different model and is
merged by a maintainer, then is carried back into `release` by a merge-commit pull request.

`main` requires an up-to-date pull request with green `hacs`, `hassfest`,
`pytest (HA 2026.8.3)`, `pytest (HA 2026.9.4)` and `pytest (HA 2026.10.4)`.
`owner-check` also runs. When changing the matrix, arrange for a maintainer
to update the required names and update this list.

## Publish and verify

A maintainer approves the merge, publication and rollback separately, and merges
with a merge commit. Stop if the resulting tree differs from the frozen tree.
End the freeze once merged.

Publish the `X.Y.Z` tag and GitHub release for HACS. Ship the tested files.
Record the version, full commit, build ID if applicable, destination, checks,
approval, compatible Perch app and Home Assistant versions, previous good version
and rollback steps. Then check the live HACS version against that record.

To roll back, withdraw the release to stop new installs. Tell existing users
which older version to select in HACS. They must downgrade themselves.

## Release checklist

1. **Version:** set `X.Y.Z` in `custom_components/perch/manifest.json` and in
   `COMPANION_VERSION` in `custom_components/perch/const.py`.
2. **Changelog:** rename `Unreleased` to `[X.Y.Z] - YYYY-MM-DD`, using the planned
   release date, and add a new empty `Unreleased` heading above it.
3. **Guides:** remove "coming in" notes for features in this release and update
   any mention of the current release.
4. **Downgrade test:** install the candidate, downgrade to the previous good
   version and check that Perch loads and paired TVs still work. Record both
   versions, the Home Assistant version, the date and the result in the release
   pull request.
5. **Tag:** `X.Y.Z`, with no `v`, on the merge commit on `main` (urgent fixes
   published from a patch branch: the tested commit on that branch).
6. **Release notes:** copy that version's section of the changelog into the
   GitHub release for the tag.

## Urgent fixes

Only critical failures or security faults affecting users qualify. Development
tools follow the ordinary route. Branch from the live tag, raise the patch
number and run every gate above scoped to the fix. While `main` contains later
unreleased work, publish from the patch branch (currently 0.1.3 from 0.1.2).
Carry the fix back to `release`. Restart any frozen build and testing.
