"""Downloads the control database and every building's database, decrypted.

    BUCKET=<bucket> .venv/bin/python -I scripts/backup.py    # what `make backup` runs

Writes backups/<time>/control.sqlite and backups/<time>/<building id>.sqlite.
The PDFs are not copied: they are never changed and the bucket keeps versions.
"""
import base64
import os
import shutil
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import boto3  # noqa: E402

import control  # noqa: E402
from store import Store  # noqa: E402


def main() -> None:
    bucket = os.environ["BUCKET"]
    s3 = boto3.client("s3")
    master = base64.b64decode(boto3.client("ssm").get_parameter(
        Name=os.environ.get("MASTER_PARAM", "/vaad/master-key"), WithDecryption=True)["Parameter"]["Value"])
    out = os.path.join("backups", datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out)
    with tempfile.TemporaryDirectory() as tmp:
        controls = Store(os.path.join(tmp, "control"), s3, bucket, prefix="control/", key=master,
                         db_name="control.sqlite", connect=control.connect)
        with controls.read() as conn:
            tenants = conn.execute("SELECT id, wrapped_key FROM tenants").fetchall()
        shutil.copy(controls.path, os.path.join(out, "control.sqlite"))
        for tid, wrapped in tenants:
            building = Store(os.path.join(tmp, tid), s3, bucket, prefix=f"t/{tid}/",
                             key=control.unwrap(master, tid, wrapped))
            with building.read():
                shutil.copy(building.path, os.path.join(out, f"{tid}.sqlite"))
    print(f"{out}: control and {len(tenants)} buildings")


if __name__ == "__main__":
    main()
