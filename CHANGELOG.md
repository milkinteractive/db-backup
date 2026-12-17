# Changelog

## 1.0.1 (2026-12-17)

- The image index carries the OCI annotations, so the GHCR package page
  shows the description.
- `SECURITY.md`: vulnerabilities go through private reporting.
- No change to the tool itself.

## 1.0.0 (2026-12-15)

- `upload`, `mirror`, `archive` and `check` for S3 buckets with Object Lock:
  age encryption, one request per object with Content-MD5 and its own
  COMPLIANCE retention, HEAD read-back, no delete call.
