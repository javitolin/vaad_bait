variable "bucket_name" { type = string }

resource "aws_s3_bucket" "vaad" {
  bucket = var.bucket_name

  # Receipts and the ledger are records the building may need years later.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "vaad" {
  bucket                  = aws_s3_bucket.vaad.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Every database save becomes a version, so any bad write can be rolled back
# (to one of the last 90, see the lifecycle rule below; the daily backups in the
# backup module go back a year).
resource "aws_s3_bucket_versioning" "vaad" {
  bucket = aws_s3_bucket.vaad.id
  versioning_configuration {
    status = "Enabled"
  }
}

# Only the database files churn: keep their 90 newest previous versions. Receipts,
# vendor files and summaries are never pruned. Each building's database sits under
# its own t/<id>/ prefix and prefixes take no wildcards, so they are matched by the
# kind=db tag every save carries. The db/ rule covers the single-building file from
# before, kept as a backup.
resource "aws_s3_bucket_lifecycle_configuration" "vaad" {
  bucket = aws_s3_bucket.vaad.id

  rule {
    id     = "db-keep-90-backups"
    status = "Enabled"
    filter {
      prefix = "db/"
    }
    noncurrent_version_expiration {
      noncurrent_days           = 1
      newer_noncurrent_versions = 90
    }
  }

  rule {
    id     = "db-tagged-keep-90-backups"
    status = "Enabled"
    filter {
      tag {
        key   = "kind"
        value = "db"
      }
    }
    noncurrent_version_expiration {
      noncurrent_days           = 1
      newer_noncurrent_versions = 90
    }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.vaad]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "vaad" {
  bucket = aws_s3_bucket.vaad.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

output "id" { value = aws_s3_bucket.vaad.id }
output "arn" { value = aws_s3_bucket.vaad.arn }
