<!-- Maintainers only: a release is a pull request from `develop` into `main`, merged with a merge commit. Merging it publishes the version. -->

## Release X.Y.Z

- [ ] `version` in `pyproject.toml` and `uv.lock` is `X.Y.Z`.
- [ ] The `Unreleased` entries of `CHANGELOG.md` are under `[X.Y.Z] - date`, and the compare links are updated. Without that dated heading nothing is published.
- [ ] The documentation describes what this release does, and the install commands still match.
- [ ] CI passes on this pull request, the `Branch flow` check included.

After merging with a merge commit:

- [ ] Approve the `pypi` environment in the `Publish` run. The workflow then creates the tag `vX.Y.Z` and the GitHub release.
- [ ] A pull request into `develop` sets `version` to the next release and runs `uv lock`.
