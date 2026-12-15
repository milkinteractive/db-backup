#!/usr/bin/env python3
"""Backups into an S3 bucket with Object Lock (COMPLIANCE).

Every object is new and dated, sent with its own COMPLIANCE retention and
Content-MD5, and read back with HEAD: a run fails unless the stored object
has the size it was sent with and is locked for the configured number of
days. The tool has no delete call.

  db-backup upload --prefix P [--label L] [--plain] FILE...
      Uploads each FILE (encrypted with age unless --plain) as
      P<stamp>[-L].<file name>[.age]. One stamp per run.
  db-backup mirror --prefix P
      Copies the source bucket into P<YYYY-MM>/: the first run of a month
      copies everything, later runs only new and changed objects. Plain
      copies, for public files.
  db-backup archive --prefix P
      Encrypted tar archives of the source bucket below P<YYYY-MM>/: the
      first run of a month writes full-<stamp>.tar.age, later runs
      changes-<stamp>.tar.age with the objects modified since that full
      archive. Each archive also holds the list of every source key.
  db-backup check --prefix P [--max-age-hours H]
      The newest object below P: fails when it is older than H hours or
      not locked for the configured days.

Destination: S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY
and BACKUP_BUCKET. Encryption: BACKUP_AGE_RECIPIENT (an age public key).
Lock: BACKUP_LOCK_DAYS (default 100). Source of mirror and archive:
SRC_S3_ENDPOINT, SRC_S3_REGION, SRC_S3_BUCKET, SRC_S3_ACCESS_KEY_ID,
SRC_S3_SECRET_ACCESS_KEY. Work files go to BACKUP_WORK_DIR (default /tmp).
No key or credential is ever printed.
"""

import argparse
import base64
import datetime as dt
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

LOCK_MODE = "COMPLIANCE"
DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
# One PUT carries at most 5 GiB; the tool never uses multipart uploads, so
# every object gets one Content-MD5 and one retention in a single request.
MAX_OBJECT = 5 * 1024**3
STAMP = "%Y%m%dT%H%M%SZ"
# Name of the key list inside every archive; source keys never start with it.
PATHS_ENTRY = ".db-backup/paths.txt"


class Failure(Exception):
    pass


def die(msg):
    raise Failure(msg)


def now():
    return dt.datetime.now(dt.timezone.utc)


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        die(f"{name} is not set")
    return value


def lock_days():
    try:
        days = int(os.environ.get("BACKUP_LOCK_DAYS", "100"))
    except ValueError:
        die("BACKUP_LOCK_DAYS is not a number")
    if days < 1:
        die("BACKUP_LOCK_DAYS must be at least 1")
    return days


def client(prefix=""):
    """S3 client for the destination, or for the source with prefix SRC_."""
    endpoint = env(f"{prefix}S3_ENDPOINT")
    if "://" not in endpoint:
        endpoint = f"https://{endpoint}"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=os.environ.get(f"{prefix}S3_REGION") or "us-east-1",
        aws_access_key_id=env(f"{prefix}S3_ACCESS_KEY_ID"),
        aws_secret_access_key=env(f"{prefix}S3_SECRET_ACCESS_KEY"),
        config=Config(
            s3={"addressing_style": "path"},
            # botocore >= 1.36 sends CRC32 trailers by default; Ceph gets
            # plain requests with Content-MD5 instead.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=10,
            read_timeout=120,
        ),
    )


def norm_prefix(prefix):
    prefix = prefix.strip("/")
    if not prefix:
        die("--prefix must not be empty")
    return prefix + "/"


def md5_of(path):
    md5 = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            md5.update(chunk)
    return md5


def lock_of(s3, bucket, key):
    head = s3.head_object(Bucket=bucket, Key=key)
    mode = head.get("ObjectLockMode")
    until = head.get("ObjectLockRetainUntilDate")
    if not mode:
        try:
            retention = s3.get_object_retention(Bucket=bucket, Key=key)["Retention"]
            mode, until = retention.get("Mode"), retention.get("RetainUntilDate")
        except ClientError:
            mode, until = None, None
    return head, mode, until


def put_locked(s3, bucket, path, key, days, metadata=None):
    """Uploads PATH as KEY with its own COMPLIANCE retention, then reads the
    object back. Fails on any mismatch."""
    size = os.path.getsize(path)
    if size >= MAX_OBJECT:
        die(f"{key}: {human(size)} is too large for one request")
    sent = now()
    with open(path, "rb") as fh:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=fh,
            ContentLength=size,
            ContentMD5=base64.b64encode(md5_of(path).digest()).decode(),
            ContentType="application/octet-stream",
            ObjectLockMode=LOCK_MODE,
            ObjectLockRetainUntilDate=sent + days * DAY,
            Metadata=metadata or {},
        )
    head, mode, until = lock_of(s3, bucket, key)
    if head["ContentLength"] != size:
        die(f"{key}: stored {head['ContentLength']} bytes, sent {size}")
    if mode != LOCK_MODE or until is None:
        die(f"{key}: not locked (mode {mode})")
    if until - sent < (days - 1) * DAY:
        die(f"{key}: locked only until {until:%Y-%m-%d %H:%M} UTC")
    return size, until


def encrypt(src, dst):
    recipient = env("BACKUP_AGE_RECIPIENT")
    if not recipient.startswith("age1"):
        die("BACKUP_AGE_RECIPIENT is no age public key")
    subprocess.run(["age", "-r", recipient, "-o", dst, src], check=True)


def workdir():
    base = os.environ.get("BACKUP_WORK_DIR") or tempfile.gettempdir()
    os.makedirs(base, mode=0o700, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


def objects(s3, bucket, prefix=""):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


# --- upload ---------------------------------------------------------------

def cmd_upload(args):
    s3, bucket, days = client(), env("BACKUP_BUCKET"), lock_days()
    prefix = norm_prefix(args.prefix)
    label = f"-{args.label}" if args.label else ""
    stamp = now().strftime(STAMP)
    for path in args.files:
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            die(f"{path}: missing or empty")
    with workdir() as tmp:
        for path in args.files:
            name = os.path.basename(path)
            key = f"{prefix}{stamp}{label}.{name}"
            source = path
            if not args.plain:
                source = os.path.join(tmp, name + ".age")
                encrypt(path, source)
                key += ".age"
            size, until = put_locked(s3, bucket, source, key, days)
            print(f"uploaded {key}: {human(size)}, {LOCK_MODE} until {until:%Y-%m-%d %H:%M} UTC")


# --- mirror ---------------------------------------------------------------

def cmd_mirror(args):
    s3, bucket, days = client(), env("BACKUP_BUCKET"), lock_days()
    src, src_bucket = client("SRC_"), env("SRC_S3_BUCKET")
    month = f"{norm_prefix(args.prefix)}{now():%Y-%m}/"
    have = {o["Key"][len(month):]: (o["Size"], o.get("ETag", "").strip('"'))
            for o in objects(s3, bucket, month)}
    first = not have
    copied = skipped = total = 0
    with workdir() as tmp:
        for o in objects(src, src_bucket):
            name = o["Key"]
            if name.endswith("/"):
                continue
            etag = o.get("ETag", "").strip('"')
            if name in have and have[name][0] == o["Size"]:
                # A single-part ETag is the MD5 on both sides; a multipart
                # source ETag is compared with the one stored at the copy.
                same = have[name][1] == etag or (
                    "-" in etag
                    and s3.head_object(Bucket=bucket, Key=month + name)
                    .get("Metadata", {}).get("source-etag") == etag)
                if same:
                    skipped += 1
                    continue
            local = os.path.join(tmp, "object")
            src.download_file(src_bucket, name, local)
            size, _ = put_locked(s3, bucket, local, month + name, days, {"source-etag": etag})
            os.remove(local)
            copied += 1
            total += size
    kind = "full set" if first else "changes"
    print(f"mirrored {src_bucket} into {month} ({kind}): {copied} copied ({human(total)}), "
          f"{skipped} unchanged, each {LOCK_MODE} for {days} days")


# --- archive --------------------------------------------------------------

def full_stamp(s3, bucket, month):
    """Time of the newest full archive of the month, or None."""
    stamps = []
    for o in objects(s3, bucket, month + "full-"):
        name = o["Key"][len(month) + len("full-"):].split(".", 1)[0]
        try:
            stamps.append(dt.datetime.strptime(name, STAMP).replace(tzinfo=dt.timezone.utc))
        except ValueError:
            continue
    return max(stamps) if stamps else None


def cmd_archive(args):
    s3, bucket, days = client(), env("BACKUP_BUCKET"), lock_days()
    src, src_bucket = client("SRC_"), env("SRC_S3_BUCKET")
    started = now()
    month = f"{norm_prefix(args.prefix)}{started:%Y-%m}/"
    since = full_stamp(s3, bucket, month)
    kind = "full" if since is None else "changes"
    keys, picked, total = [], 0, 0
    with workdir() as tmp:
        plain = os.path.join(tmp, f"{kind}.tar")
        with tarfile.open(plain, "w") as tar:
            for o in objects(src, src_bucket):
                if o["Key"].endswith("/"):
                    continue
                if o["Key"].startswith(PATHS_ENTRY):
                    die(f"source key {o['Key']} collides with the archive's key list")
                keys.append(o["Key"])
                if since is not None and o["LastModified"] < since:
                    continue
                local = os.path.join(tmp, "object")
                src.download_file(src_bucket, o["Key"], local)
                info = tar.gettarinfo(local, arcname=o["Key"])
                info.mtime = o["LastModified"].timestamp()
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with open(local, "rb") as fh:
                    tar.addfile(info, fh)
                os.remove(local)
                picked += 1
                total += o["Size"]
            listing = ("\n".join(keys) + "\n").encode() if keys else b""
            info = tarfile.TarInfo(PATHS_ENTRY)
            info.size = len(listing)
            info.mtime = started.timestamp()
            tar.addfile(info, io.BytesIO(listing))
        encrypt(plain, plain + ".age")
        key = f"{month}{kind}-{started:{STAMP}}.tar.age"
        size, until = put_locked(s3, bucket, plain + ".age", key, days)
    base = "" if since is None else f" since {since:%Y-%m-%d %H:%M} UTC"
    print(f"archived {src_bucket} as {key}: {picked} of {len(keys)} objects{base} "
          f"({human(total)}), {human(size)} encrypted, {LOCK_MODE} until {until:%Y-%m-%d %H:%M} UTC")


# --- check ----------------------------------------------------------------

def cmd_check(args):
    s3, bucket, days = client(), env("BACKUP_BUCKET"), lock_days()
    prefix = norm_prefix(args.prefix)
    newest = None
    count = 0
    for o in objects(s3, bucket, prefix):
        count += 1
        if newest is None or o["LastModified"] > newest["LastModified"]:
            newest = o
    if newest is None:
        die(f"{prefix}: no object")
    age = now() - newest["LastModified"]
    _, mode, until = lock_of(s3, bucket, newest["Key"])
    print(f"{prefix}: {count} objects, newest {newest['Key']} "
          f"({age.total_seconds() / 3600:.1f} h old), {mode or 'no lock'}"
          + (f" until {until:%Y-%m-%d %H:%M} UTC" if until else ""))
    if args.max_age_hours is not None and age > args.max_age_hours * HOUR:
        die(f"{prefix}: newest object is older than {args.max_age_hours} h")
    if mode != LOCK_MODE or until is None:
        die(f"{prefix}: newest object is not locked")
    if until - newest["LastModified"] < (days - 1) * DAY:
        die(f"{prefix}: newest object is locked for less than {days} days")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="db-backup", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("upload", help="encrypt and upload files")
    p.add_argument("--prefix", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--plain", action="store_true", help="upload without encryption")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_upload)
    p = sub.add_parser("mirror", help="monthly set of the source bucket")
    p.add_argument("--prefix", required=True)
    p.set_defaults(func=cmd_mirror)
    p = sub.add_parser("archive", help="monthly full archive plus daily changes")
    p.add_argument("--prefix", required=True)
    p.set_defaults(func=cmd_archive)
    p = sub.add_parser("check", help="age and lock of the newest object")
    p.add_argument("--prefix", required=True)
    p.add_argument("--max-age-hours", type=float)
    p.set_defaults(func=cmd_check)
    args = parser.parse_args(argv)
    if args.command == "upload" and args.label and not args.label.replace("-", "").isalnum():
        parser.error("--label may hold letters, digits and dashes only")
    try:
        args.func(args)
    except Failure as exc:
        print(f"db-backup: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"db-backup: {exc.cmd[0]} failed with exit code {exc.returncode}", file=sys.stderr)
        return 1
    except ClientError as exc:
        error = exc.response.get("Error", {})
        print(f"db-backup: S3 {exc.operation_name}: {error.get('Code')} {error.get('Message')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
