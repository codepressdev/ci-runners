# Contributing to ci-runners

Thanks for helping. Issues and pull requests are welcome here.

## How changes land

ci-runners is developed in CodePress's monorepo, and this repository is a
one-way mirror of it. Every upstream change arrives here as one commit by
`github-actions[bot]` with a `Source-Commit:` trailer. Nothing is merged on
this repository directly, so a sync never overwrites your work:

1. Open a pull request here as usual, with every commit signed off (below).
   CI runs the unit tests on GitHub-hosted runners.
2. A maintainer reviews it here. Once it is accepted, they port the change
   into the monorepo, keeping your `Signed-off-by:` line and crediting you as
   co-author there.
3. The next sync brings the change here. The maintainer then closes your pull
   request with a link to the mirror commit that carries it.

Bug reports and feature requests go in issues. Report a vulnerability as
[SECURITY.md](./SECURITY.md) says, never in a public issue.

## Sign your commits (DCO)

Every commit must carry a `Signed-off-by:` line with your name and email, the
way `git commit -s` writes it. It certifies the
[Developer Certificate of Origin 1.1](https://developercertificate.org/): that
you wrote the change, or otherwise have the right to submit it under this
repository's license. CI checks every commit of a pull request for it. To sign
commits you already made:

```bash
git rebase --signoff main
git push --force-with-lease
```

## Developing

The tests need Python 3.12 or later as `python3` and Node.js 22 or later, and
nothing else: no root, no KVM and no network.

```bash
npm test               # both suites
npm run test:linux     # linux/: python3 -m unittest
npm run test:node      # mac/: node --test
```

`.github/workflows/kvm-smoke.yml` runs `linux/bootstrap-smoke.sh` on a
GitHub-hosted runner with KVM: it builds a first image from the minimal
profile, installs fcd and boots one VM. It takes a long time, so it runs when
the image or install code changes, every week, and by hand.

## License

By contributing you agree that your contribution is licensed under the
Apache License 2.0 in [LICENSE](./LICENSE).
