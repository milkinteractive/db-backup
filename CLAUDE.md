# db-backup

Encrypts (age), uploads and verifies backups in an S3 bucket with Object
Lock (COMPLIANCE). User documentation: README.md. Consumer: milk-kubernetes,
plan `k8s/BACKUP-S3-PLAN.md`.

## Rules

- **No delete call, ever.** Expiry is the bucket's lifecycle once the lock
  ends. Every object is new and dated, and is sent with its own retention
  and Content-MD5 in one request (no multipart). It is then read back with
  HEAD.
- **Nothing secret is printed:** no keys, no credentials, no plaintext.
- **No test object ever goes to a real bucket.** Tests use moto
  (`tests/`); the first real run of a consumer is its check.
- **Public repo and image:** examples use placeholders only
  (`your-bucket`, `your-endpoint`). Never commit real hosts, buckets or
  account IDs.
- **No AI attribution in commits** (no "Co-Authored-By: Claude"). Commits
  follow the conventional commit convention, in English.

## Development

- Tests: `pip install -r requirements-dev.txt`, then
  `python -B -m unittest discover -s tests`. They need `age` and
  `age-keygen` on PATH.
- **Releases:**
  - Check the remote tags first (`git ls-remote --tags origin`) and tag
    `vX.Y.Z` higher than the latest.
  - Push the tag, then watch `gh run list --workflow docker-publish.yml
    --limit 1` and `gh run watch`.
  - `latest`, `X` and `X.Y` follow stable tags only. `vX.Y.Z-rc.N` publishes
    just its own tag.
- **Secret scanning:** run `git config core.hooksPath .githooks` once per
  clone (needs betterleaks: `brew bundle`). `betterleaks.yml` scans the
  whole history on every push and PR.
- **Dependabot:** weekly docker, pip and actions updates with a 7-day
  cooldown. A merged update needs a new tag, and consumers bump the pinned
  digest.

## Structure

```
db-backup/
├── db_backup.py              # the tool (upload, mirror, archive, check)
├── tests/test_db_backup.py   # moto-based tests
├── Dockerfile                # python:3.12-slim + Debian age + boto3
├── requirements.txt          # boto3
├── requirements-dev.txt      # + moto
├── .github/
│   ├── dependabot.yml
│   └── workflows/
│       ├── test.yml            # unit tests, image build, smoke run
│       ├── docker-publish.yml  # image + GitHub release on v* tags
│       └── betterleaks.yml     # secret scan of the whole history
├── .githooks/pre-commit      # rejects plaintext env files, keys, tokens
├── .betterleaksignore
├── .claude/settings.json
├── Brewfile
├── LICENSE                   # MIT
├── SECURITY.md               # private vulnerability reporting
└── README.md
```
