"""Tests of db_backup.py against moto's in-process S3 (Object Lock included).

  python -m unittest discover -s tests

Needs boto3, moto and the age binaries (age, age-keygen) on PATH.
"""

import datetime as dt
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import boto3
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import db_backup  # noqa: E402

ENDPOINT = "https://s3.us-east-1.amazonaws.com"
HAS_AGE = shutil.which("age") is not None and shutil.which("age-keygen") is not None


@unittest.skipUnless(HAS_AGE, "age and age-keygen are needed")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.identity = os.path.join(self.tmp, "key.txt")
        subprocess.run(["age-keygen", "-o", self.identity], check=True, capture_output=True)
        recipient = subprocess.run(["age-keygen", "-y", self.identity], check=True,
                                   capture_output=True, text=True).stdout.strip()
        environ = {
            "S3_ENDPOINT": ENDPOINT, "S3_REGION": "us-east-1",
            "S3_ACCESS_KEY_ID": "testing", "S3_SECRET_ACCESS_KEY": "testing",
            "BACKUP_BUCKET": "backups", "BACKUP_AGE_RECIPIENT": recipient,
            "BACKUP_WORK_DIR": os.path.join(self.tmp, "work"),
            "SRC_S3_ENDPOINT": ENDPOINT, "SRC_S3_REGION": "us-east-1",
            "SRC_S3_ACCESS_KEY_ID": "testing", "SRC_S3_SECRET_ACCESS_KEY": "testing",
            "SRC_S3_BUCKET": "source",
        }
        patcher = mock.patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.aws = mock_aws()
        self.aws.start()
        self.addCleanup(self.aws.stop)
        self.s3 = boto3.client("s3", region_name="us-east-1", endpoint_url=ENDPOINT)
        self.s3.create_bucket(Bucket="backups", ObjectLockEnabledForBucket=True)
        self.s3.create_bucket(Bucket="source")

    def run_tool(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = db_backup.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def keys(self, prefix=""):
        return sorted(o["Key"] for o in
                      self.s3.list_objects_v2(Bucket="backups", Prefix=prefix).get("Contents", []))

    def decrypt(self, key):
        body = self.s3.get_object(Bucket="backups", Key=key)["Body"].read()
        return subprocess.run(["age", "-d", "-i", self.identity], input=body,
                              check=True, capture_output=True).stdout

    def file(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path


class Upload(Base):
    def test_encrypts_and_locks(self):
        path = self.file("db.dump", b"dump data")
        code, out, err = self.run_tool("upload", "--prefix", "plane/pg", path)
        self.assertEqual((code, err), (0, ""))
        [key] = self.keys()
        self.assertRegex(key, r"^plane/pg/\d{8}T\d{6}Z\.db\.dump\.age$")
        self.assertEqual(self.decrypt(key), b"dump data")
        head = self.s3.head_object(Bucket="backups", Key=key)
        self.assertEqual(head["ObjectLockMode"], "COMPLIANCE")
        days = (head["ObjectLockRetainUntilDate"] - dt.datetime.now(dt.timezone.utc)).days
        self.assertIn(days, (99, 100))
        self.assertIn("COMPLIANCE until", out)

    def test_one_stamp_label_and_lock_days(self):
        a = self.file("db.dump", b"a")
        b = self.file("roles.sql.gz", b"b")
        with mock.patch.dict(os.environ, {"BACKUP_LOCK_DAYS": "31"}):
            code, _, err = self.run_tool("upload", "--prefix", "/site/mongo/", "--label", "prepromote", a, b)
        self.assertEqual((code, err), (0, ""))
        keys = self.keys()
        self.assertEqual(len(keys), 2)
        stamps = {re.match(r"site/mongo/(\d{8}T\d{6}Z)-prepromote\.", k).group(1) for k in keys}
        self.assertEqual(len(stamps), 1)
        until = self.s3.head_object(Bucket="backups", Key=keys[0])["ObjectLockRetainUntilDate"]
        self.assertIn((until - dt.datetime.now(dt.timezone.utc)).days, (30, 31))

    def test_plain(self):
        path = self.file("photo.jpg", b"public")
        self.assertEqual(self.run_tool("upload", "--prefix", "media", "--plain", path)[0], 0)
        [key] = self.keys()
        self.assertTrue(key.endswith(".photo.jpg"))
        self.assertEqual(self.s3.get_object(Bucket="backups", Key=key)["Body"].read(), b"public")

    def test_empty_file_fails_before_any_upload(self):
        good = self.file("db.dump", b"x")
        empty = self.file("roles.sql.gz", b"")
        code, _, err = self.run_tool("upload", "--prefix", "p", good, empty)
        self.assertEqual(code, 1)
        self.assertIn("missing or empty", err)
        self.assertEqual(self.keys(), [])

    def test_bucket_without_object_lock_fails(self):
        self.s3.create_bucket(Bucket="unlocked")
        with mock.patch.dict(os.environ, {"BACKUP_BUCKET": "unlocked"}):
            code, _, err = self.run_tool("upload", "--prefix", "p", self.file("db.dump", b"x"))
        self.assertEqual(code, 1)
        self.assertIn("db-backup:", err)

    def test_no_recipient_fails(self):
        with mock.patch.dict(os.environ, {"BACKUP_AGE_RECIPIENT": ""}):
            code, _, err = self.run_tool("upload", "--prefix", "p", self.file("db.dump", b"x"))
        self.assertEqual(code, 1)
        self.assertIn("BACKUP_AGE_RECIPIENT is not set", err)

    def test_bad_label(self):
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                db_backup.main(["upload", "--prefix", "p", "--label", "a/b", self.file("db.dump", b"x")])


class Mirror(Base):
    def put_source(self, key, data):
        self.s3.put_object(Bucket="source", Key=key, Body=data)

    def test_full_set_then_changes_then_new_month(self):
        self.put_source("a.png", b"aaa")
        self.put_source("dir/b.png", b"bbb")
        self.put_source("dir/", b"")
        december = dt.datetime(2026, 12, 15, 2, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(db_backup, "now", return_value=december):
            code, out, _ = self.run_tool("mirror", "--prefix", "milk-site")
            self.assertEqual(code, 0)
            self.assertIn("(full set): 2 copied", out)
            self.assertEqual(self.keys(), ["milk-site/2026-12/a.png", "milk-site/2026-12/dir/b.png"])
            head = self.s3.head_object(Bucket="backups", Key="milk-site/2026-12/a.png")
            self.assertEqual(head["ObjectLockMode"], "COMPLIANCE")

            code, out, _ = self.run_tool("mirror", "--prefix", "milk-site")
            self.assertIn("(changes): 0 copied", out)
            self.assertIn("2 unchanged", out)

            self.put_source("dir/b.png", b"BBB")
            self.put_source("c.png", b"c")
            code, out, _ = self.run_tool("mirror", "--prefix", "milk-site")
            self.assertIn("(changes): 2 copied", out)
            body = self.s3.get_object(Bucket="backups", Key="milk-site/2026-12/dir/b.png")["Body"].read()
            self.assertEqual(body, b"BBB")

        january = dt.datetime(2027, 1, 1, 2, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(db_backup, "now", return_value=january):
            code, out, _ = self.run_tool("mirror", "--prefix", "milk-site")
        self.assertIn("(full set): 3 copied", out)
        self.assertEqual(len(self.keys("milk-site/2027-01/")), 3)


class Archive(Base):
    def put_source(self, key, data):
        self.s3.put_object(Bucket="source", Key=key, Body=data)

    def members(self, key):
        with tarfile.open(fileobj=io.BytesIO(self.decrypt(key))) as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}

    def test_full_then_changes(self):
        self.put_source("u/a.jpg", b"a")
        self.put_source("u/b.jpg", b"b")
        time.sleep(1.1)
        code, out, err = self.run_tool("archive", "--prefix", "plane/uploads")
        self.assertEqual((code, err), (0, ""))
        [full] = self.keys()
        self.assertRegex(full, r"^plane/uploads/\d{4}-\d{2}/full-\d{8}T\d{6}Z\.tar\.age$")
        files = self.members(full)
        self.assertEqual(files["u/a.jpg"], b"a")
        self.assertEqual(files["u/b.jpg"], b"b")
        self.assertEqual(files[db_backup.PATHS_ENTRY], b"u/a.jpg\nu/b.jpg\n")

        time.sleep(1.1)
        self.put_source("u/b.jpg", b"B")
        self.s3.delete_object(Bucket="source", Key="u/a.jpg")
        self.put_source("u/c.jpg", b"c")
        time.sleep(1.1)
        code, out, _ = self.run_tool("archive", "--prefix", "plane/uploads")
        self.assertEqual(code, 0)
        self.assertIn("2 of 2 objects since", out)
        [changes] = [k for k in self.keys() if "/changes-" in k]
        files = self.members(changes)
        self.assertEqual(set(files), {"u/b.jpg", "u/c.jpg", db_backup.PATHS_ENTRY})
        self.assertEqual(files["u/b.jpg"], b"B")
        self.assertEqual(files[db_backup.PATHS_ENTRY], b"u/b.jpg\nu/c.jpg\n")

    def test_unchanged_day_still_writes_the_key_list(self):
        self.put_source("u/a.jpg", b"a")
        time.sleep(1.1)
        self.run_tool("archive", "--prefix", "plane/uploads")
        time.sleep(1.1)
        code, out, _ = self.run_tool("archive", "--prefix", "plane/uploads")
        self.assertEqual(code, 0)
        self.assertIn("0 of 1 objects since", out)
        [changes] = [k for k in self.keys() if "/changes-" in k]
        self.assertEqual(self.members(changes), {db_backup.PATHS_ENTRY: b"u/a.jpg\n"})


class Check(Base):
    def test_fresh_and_locked(self):
        self.run_tool("upload", "--prefix", "kener/pg", self.file("db.dump", b"x"))
        code, out, err = self.run_tool("check", "--prefix", "kener/pg", "--max-age-hours", "26")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("1 objects", out)

    def test_stale(self):
        self.run_tool("upload", "--prefix", "kener/pg", self.file("db.dump", b"x"))
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=30)
        with mock.patch.object(db_backup, "now", return_value=later):
            code, _, err = self.run_tool("check", "--prefix", "kener/pg", "--max-age-hours", "26")
        self.assertEqual(code, 1)
        self.assertIn("older than 26", err)

    def test_empty_prefix(self):
        code, _, err = self.run_tool("check", "--prefix", "nothing")
        self.assertEqual(code, 1)
        self.assertIn("no object", err)

    def test_unlocked_object(self):
        self.s3.put_object(Bucket="backups", Key="kener/pg/old.dump", Body=b"x")
        code, _, err = self.run_tool("check", "--prefix", "kener/pg")
        self.assertEqual(code, 1)
        self.assertIn("not locked", err)


if __name__ == "__main__":
    unittest.main()
