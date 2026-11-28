variable "bucket_arn" { type = string }

# A daily copy of the whole bucket (every building's database and files, and the
# control database), kept for a year in a vault nobody can empty early.
resource "aws_backup_vault" "vaad" {
  name = "vaad"
}

# Compliance mode: three days after the first apply the lock can no longer be
# changed or removed, and no recovery point can be deleted before its 365 days,
# not even by the account's root user. That is the point: a mistake or a stolen
# admin login cannot take the backups with it.
resource "aws_backup_vault_lock_configuration" "vaad" {
  backup_vault_name   = aws_backup_vault.vaad.name
  min_retention_days  = 365
  changeable_for_days = 3
}

resource "aws_backup_plan" "daily" {
  name = "vaad-daily"

  rule {
    rule_name         = "daily-keep-365"
    target_vault_name = aws_backup_vault.vaad.name
    # 01:00 UTC is 03:00-04:00 in Israel, when nobody is saving.
    schedule          = "cron(0 1 * * ? *)"
    start_window      = 60
    completion_window = 360

    lifecycle {
      delete_after = 365
    }
  }
}

resource "aws_iam_role" "backup" {
  name = "vaad-backup"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "backup.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "backup" {
  for_each = toset([
    "arn:aws:iam::aws:policy/AWSBackupServiceRolePolicyForS3Backup",
    "arn:aws:iam::aws:policy/AWSBackupServiceRolePolicyForS3Restore",
  ])
  role       = aws_iam_role.backup.name
  policy_arn = each.value
}

resource "aws_backup_selection" "bucket" {
  name         = "vaad-bucket"
  plan_id      = aws_backup_plan.daily.id
  iam_role_arn = aws_iam_role.backup.arn
  resources    = [var.bucket_arn]
}

output "vault_name" { value = aws_backup_vault.vaad.name }
