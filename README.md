# db-backup

[![test](https://github.com/milkinteractive/db-backup/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/milkinteractive/db-backup/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/milkinteractive/db-backup)](https://github.com/milkinteractive/db-backup/releases/latest)
[![image](https://img.shields.io/badge/image-ghcr.io%2Fmilkinteractive%2Fdb--backup-blue?logo=docker&logoColor=white)](https://github.com/milkinteractive/db-backup/pkgs/container/db-backup)
[![license](https://img.shields.io/github/license/milkinteractive/db-backup)](LICENSE)

Encrypts, uploads and verifies backups in an S3 bucket with Object Lock
(COMPLIANCE mode). It is built for Kubernetes CronJobs: the database's own
image writes the dump in an init container, and db-backup encrypts it with
[age](https://age-encryption.org), uploads it, and reads the lock back.

Every upload follows the same steps:

- It creates a new, dated object. Nothing is overwritten or synced in place.
- The object goes up in one request with `Content-MD5`, mode `COMPLIANCE`
  and its own retain-until date. A changed bucket default therefore does
  not reach it.
- A `HEAD` afterwards must show the size that was sent and a lock of the
  configured number of days. Otherwise the run fails.
- The tool has no delete call. Old objects go through the bucket's
  lifecycle rules once their lock has ended.

The cluster holds only the age public key. Even a leaked S3 key can neither
read nor delete the backups.

## Commands

```
db-backup upload --prefix P [--label L] [--plain] FILE...
db-backup mirror --prefix P
db-backup archive --prefix P
db-backup check --prefix P [--max-age-hours H]
```

- **`upload`**: uploads each file as `P<stamp>[-L].<file name>.age`, with
  one stamp per run (`YYYYMMDDTHHMMSSZ`, UTC). `--plain` skips the
  encryption, for public files.
- **`mirror`**: copies the source bucket into `P<YYYY-MM>/`, without
  encryption. The first run of a month copies every object; later runs
  copy only new and changed ones. Every file therefore has a locked copy
  that is at most a month old. Meant for public media.
- **`archive`**: writes encrypted tar archives of the source bucket into
  `P<YYYY-MM>/`.
  - The first run of a month writes `full-<stamp>.tar.age`.
  - Later runs write `changes-<stamp>.tar.age` with the objects modified
    since that full archive.
  - Every archive holds `.db-backup/paths.txt`, the list of all source keys
    at that time. A restore unpacks the full archive, then the newest
    changes archive, and drops what the list no longer names.
- **`check`**: reports the newest object below `P`. It fails when the
  object is older than `H` hours or is not locked for the configured days.

## Configuration

| Variable | Used by | Meaning |
| --- | --- | --- |
| `S3_ENDPOINT`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | all | destination S3 (path-style addressing) |
| `BACKUP_BUCKET` | all | destination bucket; it must have Object Lock enabled |
| `BACKUP_LOCK_DAYS` | all | days of COMPLIANCE retention, default `100` |
| `BACKUP_AGE_RECIPIENT` | upload, archive | age public key (`age1…`) |
| `SRC_S3_ENDPOINT`, `SRC_S3_REGION`, `SRC_S3_BUCKET`, `SRC_S3_ACCESS_KEY_ID`, `SRC_S3_SECRET_ACCESS_KEY` | mirror, archive | source bucket |
| `BACKUP_WORK_DIR` | all | work files, default `/tmp` |

No key or credential is ever printed.

## Kubernetes example

The dump comes from the database image; db-backup runs read-only as
UID 65532, with an `emptyDir` at `/tmp`.

```yaml
initContainers:
  - name: dump
    image: postgres:18
    command: [sh, -ec]
    args:
      - |
        pg_dump -Fc -f /backup/db.dump
        pg_restore --list /backup/db.dump | grep -q ' TABLE DATA '
    envFrom: [{ secretRef: { name: your-db-secret } }]  # PGHOST, PGUSER, ...
    volumeMounts: [{ name: backup, mountPath: /backup }]
containers:
  - name: upload
    image: ghcr.io/milkinteractive/db-backup:1
    args: [upload, --prefix, your-app/pg, /backup/db.dump]
    envFrom: [{ secretRef: { name: your-backup-secret } }]  # S3_*, BACKUP_*
    volumeMounts:
      - { name: backup, mountPath: /backup, readOnly: true }
      - { name: tmp, mountPath: /tmp }
```

## Restore

Restores run where the age private key is, never in the cluster:

```sh
aws s3 cp s3://your-bucket/your-app/pg/<stamp>.db.dump.age . --endpoint-url https://your-endpoint
age -d -i your-key.txt -o db.dump <stamp>.db.dump.age
pg_restore --list db.dump
```

## Development

```sh
pip install -r requirements-dev.txt   # boto3, moto
python -B -m unittest discover -s tests
```

The tests run against moto's in-process S3, Object Lock included, and need
`age` and `age-keygen` on PATH. Releases are git tags `vX.Y.Z`. The
`docker-publish` workflow builds `ghcr.io/milkinteractive/db-backup` for
amd64 and arm64.

## License

MIT, see [LICENSE](LICENSE).
