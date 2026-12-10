<!-- Maintainers only: a release is a pull request from `develop` into `main`, merged with a merge commit. -->

## Release X.Y.Z

- [ ] `version` in `pyproject.toml` and `uv.lock` is `X.Y.Z`.
- [ ] The `Unreleased` entries of `CHANGELOG.md` are under `[X.Y.Z]` with the date, and the compare links are updated.
- [ ] The documentation describes what this release does, and the install commands still match.
- [ ] CI passes on this pull request, the `Branch flow` check included.

After merging with a merge commit:

- [ ] Tag the merge commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
- [ ] Approve the `pypi` environment in the `Publish` run.
- [ ] A pull request into `develop` sets `version` to the next release and runs `uv lock`.
