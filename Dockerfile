# db-backup: encrypt, upload and verify backups in an S3 bucket with Object
# Lock. The dumps come from the database's own image in an init container;
# this image only needs Python, boto3 and age.
#
# Base image pinned by digest: a rebuild then really pulls the Debian
# security fixes instead of a cached layer, and Dependabot (docker ecosystem)
# proposes the digest refreshes.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# age from Debian (1.2 on trixie): encrypts to X25519 recipients.
RUN apt-get update \
    && apt-get install -y --no-install-recommends age \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY db_backup.py /usr/local/bin/db-backup
RUN chmod 0755 /usr/local/bin/db-backup

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BACKUP_WORK_DIR=/tmp

# Non-root; the pod mounts an emptyDir at /tmp for the work files, so the
# root filesystem can stay read-only.
USER 65532:65532

ENTRYPOINT ["db-backup"]
