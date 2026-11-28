import hashlib
import io
import tempfile
import unittest

from botocore.exceptions import ClientError
from cryptography.exceptions import InvalidTag

from store import Conflict, Store


def _error(status: int, op: str) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class FakeS3:
    """Just enough of S3's conditional reads and writes."""

    def __init__(self):
        self.objects = {}
        self.tags = {}

    def get_object(self, Bucket, Key, IfNoneMatch=None):
        if Key not in self.objects:
            raise _error(404, "GetObject")
        etag, body = self.objects[Key]
        if IfNoneMatch == etag:
            raise _error(304, "GetObject")
        return {"ETag": etag, "Body": io.BytesIO(body)}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfMatch=None, IfNoneMatch=None, Tagging=None):
        current = self.objects.get(Key)
        if (IfNoneMatch == "*" and current) or (IfMatch is not None and (not current or current[0] != IfMatch)):
            raise _error(412, "PutObject")
        data = Body.read() if hasattr(Body, "read") else Body
        etag = f'"{hashlib.md5(data).hexdigest()}"'
        self.objects[Key] = (etag, data)
        self.tags[Key] = Tagging
        return {"ETag": etag}


KEY = b"k" * 32


def owner(store: Store, apt: int) -> str:
    with store.read() as conn:
        return conn.execute("SELECT owner FROM apartments WHERE id = ?", (apt,)).fetchone()[0]


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3()
        self.dirs = [tempfile.TemporaryDirectory() for _ in range(2)]
        # Two Lambda instances sharing one bucket.
        self.a, self.b = (Store(d.name, self.s3, "bucket", prefix="t/one/", key=KEY) for d in self.dirs)

    def tearDown(self):
        for d in self.dirs:
            d.cleanup()

    def test_stale_write_is_rejected_and_nothing_is_lost(self):
        with self.a.write() as conn:
            conn.execute("UPDATE apartments SET owner = 'a1' WHERE id = 1")
        self.assertEqual(owner(self.b, 1), "a1")

        with self.assertRaises(Conflict):
            with self.b.write() as conn:
                conn.execute("UPDATE apartments SET owner = 'b' WHERE id = 2")
                # a saves while b's request is still running.
                with self.a.write() as other:
                    other.execute("UPDATE apartments SET owner = 'a2' WHERE id = 1")

        self.assertEqual((owner(self.b, 1), owner(self.b, 2)), ("a2", ""))
        with self.b.write() as conn:
            conn.execute("UPDATE apartments SET owner = 'b' WHERE id = 2")
        self.assertEqual((owner(self.a, 1), owner(self.a, 2)), ("a2", "b"))

    def test_first_save_refuses_to_overwrite_an_existing_database(self):
        with self.assertRaises(Conflict):
            with self.b.write() as conn:
                conn.execute("UPDATE apartments SET owner = 'b' WHERE id = 1")
                with self.a.write() as other:
                    other.execute("UPDATE apartments SET owner = 'a' WHERE id = 1")
        self.assertEqual(owner(self.b, 1), "a")


    def test_objects_are_encrypted_and_only_open_where_they_were_stored(self):
        with self.a.write() as conn:
            conn.execute("UPDATE apartments SET owner = 'Secret Owner' WHERE id = 1")
        self.a.put_file("receipts/2026/1000.pdf", b"%PDF secret", "application/pdf")
        stored = {key: data for key, (_, data) in self.s3.objects.items()}
        self.assertEqual(set(stored), {"t/one/db/vaad.sqlite", "t/one/receipts/2026/1000.pdf"})
        self.assertEqual(self.s3.tags["t/one/db/vaad.sqlite"], "kind=db")
        for data in stored.values():
            self.assertNotIn(b"Secret", data)
            self.assertNotIn(b"SQLite format", data)
        self.assertEqual(self.b.get_file("receipts/2026/1000.pdf"), b"%PDF secret")

        # Copied into another building's folder: neither that building's key nor this one's opens it.
        etag_and_data = self.s3.objects["t/one/receipts/2026/1000.pdf"]
        self.s3.objects["t/two/receipts/2026/1000.pdf"] = etag_and_data
        with tempfile.TemporaryDirectory() as d:
            for key in (b"o" * 32, KEY):
                with self.subTest(key=key[:1]), self.assertRaises(InvalidTag):
                    Store(d, self.s3, "bucket", prefix="t/two/", key=key).get_file("receipts/2026/1000.pdf")

    def test_s3_without_a_key_is_refused(self):
        with self.assertRaises(ValueError):
            Store(self.dirs[0].name, self.s3, "bucket")



class MoveToBuildingsTest(unittest.TestCase):
    """scripts/move_to_buildings.py, the one-time move to the multi-building layout."""

    def test_move_copies_everything_encrypted_and_registers_the_building_last(self):
        import os
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
        import control
        import move_to_buildings

        s3, master = FakeS3(), b"m" * 32
        with tempfile.TemporaryDirectory() as old_dir, tempfile.TemporaryDirectory() as tmp:
            old = Store(old_dir)
            with old.write() as conn:
                conn.execute("UPDATE apartments SET owner = 'Old Owner' WHERE id = 1")
            with open(old.path, "rb") as f:
                old_db = f.read()
            files = {"receipts/2026/1000.pdf": (b"%PDF receipt", "application/pdf")}
            controls = Store(os.path.join(tmp, "control"), s3, "bucket", prefix="control/", key=master,
                             db_name="control.sqlite", connect=control.connect)
            at = lambda tid, key, fresh: Store(os.path.join(tmp, "fresh" if fresh else "t", tid), s3, "bucket",  # noqa: E731
                                               prefix=f"t/{tid}/", key=key)
            tid = move_to_buildings.move(old_db, files, controls, master, at, "Building", "t@example.com", tmp)

            with controls.read() as conn:
                (wrapped,) = conn.execute("SELECT wrapped_key FROM tenants WHERE id = ?", (tid,)).fetchone()
                self.assertEqual(control.memberships(conn, "t@example.com")[0]["role"], control.TREASURER)
            moved = Store(os.path.join(tmp, "again"), s3, "bucket", prefix=f"t/{tid}/",
                          key=control.unwrap(master, tid, wrapped))
            self.assertEqual(owner(moved, 1), "Old Owner")
            self.assertEqual(moved.get_file("receipts/2026/1000.pdf"), b"%PDF receipt")
            self.assertNotIn(b"%PDF", s3.objects[f"t/{tid}/receipts/2026/1000.pdf"][1])
            with self.assertRaises(SystemExit):
                move_to_buildings.move(old_db, files, controls, master, at, "Again", "t@example.com", tmp)


if __name__ == "__main__":
    unittest.main()
