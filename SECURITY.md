# Security policy

## Supported versions

Fixes go into the latest release only. The image tags `1` and `latest`
follow it.

## Reporting a vulnerability

Please do not open a public issue. Report it privately through
[Report a vulnerability](https://github.com/milkinteractive/db-backup/security/advisories/new)
in this repository's Security tab.

Reports of particular interest are those where db-backup could:

- print a key, a credential or plaintext data,
- upload an object without encryption although `--plain` was not given,
- upload an object without a COMPLIANCE lock, or with a shorter one than
  `BACKUP_LOCK_DAYS`,
- delete or overwrite an existing object,
- report success although the read-back did not match.
