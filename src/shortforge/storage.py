"""Media storage. Nodes share nothing on disk: anything another process needs goes through here."""
import re
import shutil
from functools import lru_cache, wraps
from pathlib import Path
from typing import BinaryIO, Protocol

from .config import settings
from .coordination import Deferred
from .telemetry import TOOL_CALLS

_KEY = re.compile(r"^jobs/[a-z0-9]+/[a-z]+/[A-Za-z0-9._-]+$")


def key(job_id: str, kind: str, name: str) -> str:
    k = f"jobs/{job_id}/{kind}/{name}"
    if not _KEY.match(k) or ".." in k:
        raise ValueError("bad storage key")
    return k


class Storage(Protocol):
    def put(self, k: str, src: BinaryIO) -> None: ...
    def get(self, k: str, dest: Path) -> Path: ...
    def exists(self, k: str) -> bool: ...
    def open(self, k: str, rng: str | None) -> tuple: ...
    def delete_job(self, job_id: str) -> None: ...


class LocalStorage:
    def __init__(self):
        self.root = settings().data_dir / "store"

    def path(self, k: str) -> Path:
        return self.root / k

    def put(self, k, src):
        p = self.path(k)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".part")
        with tmp.open("wb") as f:
            shutil.copyfileobj(src, f)
        tmp.replace(p)

    def get(self, k, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.path(k), dest)
        return dest

    def exists(self, k):
        return self.path(k).is_file()

    def open(self, k, rng):
        return self.path(k), None

    def delete_job(self, job_id):
        shutil.rmtree(self.root / "jobs" / job_id, ignore_errors=True)


def _outage_waits(fn):
    """A storage outage must not fail a job whose videos are already paid for: it waits instead."""
    @wraps(fn)
    def wrapped(*a, **kw):
        from boto3.exceptions import Boto3Error
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            return fn(*a, **kw)
        except ClientError as e:
            if e.response["ResponseMetadata"].get("HTTPStatusCode", 500) in (404, 416):
                raise  # a missing file or a bad byte range is not an outage
            cause: Exception = e
        except (BotoCoreError, Boto3Error) as e:
            cause = e
        TOOL_CALLS.labels(f"storage.{fn.__name__}", "unavailable").inc()
        raise Deferred("media storage is unavailable", 60) from cause
    return wrapped


class S3Storage:
    def __init__(self):
        import boto3
        from botocore.config import Config
        c = settings()
        self.bucket = c.s3_bucket
        # With no keys given, boto3 uses the pod's IAM role, which is better than static keys.
        creds = {"aws_access_key_id": c.s3_access_key.get_secret_value(),
                 "aws_secret_access_key": c.s3_secret_key.get_secret_value()
                 } if c.s3_access_key.get_secret_value() else {}
        self.s3 = boto3.client("s3", endpoint_url=c.s3_endpoint or None, **creds, config=Config(
            retries={"max_attempts": 4, "mode": "standard"}, connect_timeout=5, read_timeout=60,
            s3={"addressing_style": "path" if c.s3_endpoint else "auto"}))

    @_outage_waits
    def put(self, k, src):
        self.s3.upload_fileobj(src, self.bucket, k)

    @_outage_waits
    def get(self, k, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        self.s3.download_file(self.bucket, k, str(tmp))
        tmp.replace(dest)
        return dest

    @_outage_waits
    def exists(self, k):
        from botocore.exceptions import ClientError
        try:
            self.s3.head_object(Bucket=self.bucket, Key=k)
            return True
        except ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return False
            raise

    @_outage_waits
    def open(self, k, rng):
        kw = {"Range": rng} if rng else {}
        return None, self.s3.get_object(Bucket=self.bucket, Key=k, **kw)

    @_outage_waits
    def delete_job(self, job_id):
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=f"jobs/{job_id}/")
        for page in pages:
            if objs := [{"Key": o["Key"]} for o in page.get("Contents", [])]:
                self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": objs})


@lru_cache
def storage() -> Storage:
    return S3Storage() if settings().storage == "s3" else LocalStorage()


def put_file(k: str, path: Path) -> str:
    with path.open("rb") as f:
        storage().put(k, f)
    return k
