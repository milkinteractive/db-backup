# Changelog

## 1.0.0 (2026-12-15)

- `upload`, `mirror`, `archive` and `check` for S3 buckets with Object Lock:
  age encryption, one request per object with Content-MD5 and its own
  COMPLIANCE retention, HEAD read-back, no delete call.
