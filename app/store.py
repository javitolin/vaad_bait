"""Each building's database is one SQLite file kept in S3, next to its PDFs.

Each Lambda instance keeps a copy in /tmp keyed by ETag and writes back with
If-Match, so a save that raced another one fails instead of overwriting it.
Without a bucket (local dev) the same calls work against a directory.

In S3 every object is encrypted with the building's own key, and the object's
full key is bound into the encryption: a file moved or copied anywhere else,
another building's folder included, no longer decrypts.
"""
import contextlib
import os

from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import db


class Conflict(Exception):
    """Another save landed first; this change was not stored."""


def _status(exc: ClientError) -> int:
    return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)


def seal(key: bytes, data: bytes, aad: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad.encode())


def unseal(key: bytes, blob: bytes, aad: str) -> bytes:
    return AESGCM(key).decrypt(blob[:12], blob[12:], aad.encode())


class Store:
    def __init__(self, root: str, s3=None, bucket: str | None = None, *, prefix: str = "", key: bytes | None = None,
                 db_name: str = "vaad.sqlite", connect=db.connect):
        if s3 is not None and key is None:
            raise ValueError("objects in S3 are always encrypted")
        os.makedirs(root, exist_ok=True)
        self.root = root
        self.s3 = s3
        self.bucket = bucket
        self.prefix = prefix
        self.key = key
        self.db_key = f"{prefix}db/{db_name}"
        self.path = os.path.join(root, db_name)
        self.connect = connect
        self.etag: str | None = None

    @contextlib.contextmanager
    def read(self):
        self._refresh()
        conn = self.connect(self.path)
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def write(self):
        self._refresh()
        conn = self.connect(self.path)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._upload()

    def location(self, key: str) -> str:
        """Where a stored file lives, in a form someone can look it up by."""
        return f"s3://{self.bucket}/{self.prefix}{key}" if self.s3 else os.path.abspath(os.path.join(self.root, key))

    def put_file(self, key: str, body: bytes, content_type: str) -> None:
        if self.s3 is None:
            path = os.path.join(self.root, key)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(body)
            return
        full = self.prefix + key
        self.s3.put_object(Bucket=self.bucket, Key=full, Body=seal(self.key, body, full), ContentType=content_type)

    def get_file(self, key: str) -> bytes | None:
        if self.s3 is None:
            path = os.path.join(self.root, key)
            if not os.path.exists(path):
                return None
            with open(path, "rb") as f:
                return f.read()
        full = self.prefix + key
        try:
            blob = self.s3.get_object(Bucket=self.bucket, Key=full)["Body"].read()
        except ClientError as exc:
            if _status(exc) == 404:
                return None
            raise
        return unseal(self.key, blob, full)

    def import_db(self, data: bytes) -> None:
        """Stores a whole database as this store's first one; refuses if one already exists."""
        with open(self.path, "wb") as f:
            f.write(data)
        self.etag = None
        self._upload()

    def _refresh(self) -> None:
        if self.s3 is None:
            return
        request = {"Bucket": self.bucket, "Key": self.db_key}
        if self.etag and os.path.exists(self.path):
            request["IfNoneMatch"] = self.etag
        try:
            obj = self.s3.get_object(**request)
        except ClientError as exc:
            if _status(exc) == 304:
                return
            if _status(exc) == 404:
                # First run: start from an empty database, created on the first save.
                self._discard()
                return
            raise
        part = self.path + ".part"
        with open(part, "wb") as f:
            f.write(unseal(self.key, obj["Body"].read(), self.db_key))
        os.replace(part, self.path)
        self.etag = obj["ETag"]

    def _upload(self) -> None:
        if self.s3 is None:
            return
        condition = {"IfMatch": self.etag} if self.etag else {"IfNoneMatch": "*"}
        with open(self.path, "rb") as f:
            body = seal(self.key, f.read(), self.db_key)
        try:
            # The tag is what the lifecycle rule keeping 30 old versions matches.
            response = self.s3.put_object(
                Bucket=self.bucket, Key=self.db_key, Body=body, Tagging="kind=db",
                ContentType="application/octet-stream", **condition,
            )
        except ClientError as exc:
            # The local copy now holds a commit S3 never got; drop it so the next
            # request starts again from what is actually stored.
            self._discard()
            if _status(exc) in (409, 412):
                raise Conflict() from exc
            raise
        self.etag = response["ETag"]

    def _discard(self) -> None:
        self.etag = None
        with contextlib.suppress(FileNotFoundError):
            os.remove(self.path)
