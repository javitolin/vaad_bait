"""One-time move of the single-building data into the multi-building layout.

    .venv/bin/python -I scripts/move_to_buildings.py --name NAME --email TREASURER --data-dir .devdata
    BUCKET=<bucket> .venv/bin/python -I scripts/move_to_buildings.py --name NAME --email TREASURER

Copies db/vaad.sqlite and every receipts/, expenses/ and summaries/ file into
t/<id>/, encrypted with a new building key (in S3), checks the copy reads back the
same, then adds the building and its treasurer to the control database. The old
files stay where they are, as a backup. Refuses to run once the control database
has any building.
"""
import argparse
import base64
import mimetypes
import os
import sqlite3
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import boto3  # noqa: E402

import control  # noqa: E402
from store import Store  # noqa: E402

FOLDERS = ("receipts/", "expenses/", "summaries/")


def counts(path: str) -> tuple[int, ...]:
    conn = sqlite3.connect(path)
    try:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("payments", "receipts", "expenses"))
    finally:
        conn.close()


def move(old_db: bytes, files: dict[str, tuple[bytes, str]], controls: Store, master: bytes, building_at,
         name: str, email: str, scratch: str) -> str:
    """building_at(tid, key, fresh) gives the new building's Store; fresh=True one with an empty cache."""
    with controls.read() as conn:
        if conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]:
            raise SystemExit("the control database already has buildings; nothing done")
    tid = control.new_tid()
    key, wrapped = control.new_tenant_key(master, tid)
    building = building_at(tid, key, False)
    building.import_db(old_db)
    for k, (body, content_type) in files.items():
        building.put_file(k, body, content_type)

    old = os.path.join(scratch, "old.sqlite")
    with open(old, "wb") as f:
        f.write(old_db)
    check = building_at(tid, key, True)
    with check.read():
        moved = counts(check.path)
    if moved != counts(old) or any(check.get_file(k) != body for k, (body, _) in files.items()):
        raise SystemExit("the copy does not read back the same; the control database was not touched")

    # Last: until this row exists, nobody can reach the copied building.
    with controls.write() as conn:
        control.add_tenant(conn, tid, name, wrapped, datetime.now())
        control.add_member(conn, tid, email, control.TREASURER, None, datetime.now())
    print(f"building {tid}: payments, receipts, expenses = {moved}; {len(files)} files; treasurer {email}")
    return tid


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True, help="the building's name, as the admin page shows it")
    parser.add_argument("--email", required=True, help="its treasurer's login")
    parser.add_argument("--data-dir", help="local data directory instead of BUCKET")
    args = parser.parse_args()
    bucket = os.environ.get("BUCKET")
    if bool(bucket) == bool(args.data_dir):
        sys.exit("set BUCKET or --data-dir, not both")

    with tempfile.TemporaryDirectory() as tmp:
        if bucket:
            s3 = boto3.client("s3")
            master = base64.b64decode(boto3.client("ssm").get_parameter(
                Name=os.environ.get("MASTER_PARAM", "/vaad/master-key"), WithDecryption=True)["Parameter"]["Value"])
            old_db = s3.get_object(Bucket=bucket, Key="db/vaad.sqlite")["Body"].read()
            files = {}
            for folder in FOLDERS:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=folder):
                    for o in page.get("Contents", []):
                        obj = s3.get_object(Bucket=bucket, Key=o["Key"])
                        files[o["Key"]] = (obj["Body"].read(), obj.get("ContentType", "application/octet-stream"))
            root = tmp
        else:
            s3, master, root = None, control.DEV_MASTER, args.data_dir
            with open(os.path.join(root, "vaad.sqlite"), "rb") as f:
                old_db = f.read()
            files = {}
            for folder in FOLDERS:
                for d, _, names in os.walk(os.path.join(root, folder)):
                    for n in names:
                        k = os.path.relpath(os.path.join(d, n), root)
                        with open(os.path.join(root, k), "rb") as f:
                            files[k] = (f.read(), mimetypes.guess_type(k)[0] or "application/octet-stream")

        controls = Store(os.path.join(root, "control"), s3, bucket, prefix="control/", key=master,
                         db_name="control.sqlite", connect=control.connect)

        def building_at(tid: str, key: bytes, fresh: bool) -> Store:
            cache = os.path.join(tmp, "check", tid) if fresh and s3 else os.path.join(root, "t", tid)
            return Store(cache, s3, bucket, prefix=f"t/{tid}/", key=key)

        move(old_db, files, controls, master, building_at, args.name, args.email, tmp)


if __name__ == "__main__":
    main()
