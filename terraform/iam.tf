# -----------------------------------------------------------------------------
# IAM Role and Instance Profile for MultiQuant EC2 Bot Instance
# Follows AWS Principle of Least Privilege:
# 1. AmazonSSMManagedInstanceCore: Zero-port remote shell access via Session Manager
# 2. Secrets Manager Read: Secure retrieval of Binance API Key & Secret
# 3. S3 Backup: Automated encrypted daily backup of SQLite state database
# -----------------------------------------------------------------------------

data "aws_caller_identity" "current" {}

resource "aws_iam_role" "bot_role" {
  name        = "${var.project_name}-ec2-role-${var.environment}"
  description = "Execution role for MultiQuant trading bot EC2 instance"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ec2.amazonaws.com"
        }
      }
    ]
  })
}

# 1. Attach AWS Managed SSM Policy (Enables SSH-free terminal access & port forwarding)
resource "aws_iam_role_policy_attachment" "ssm_managed" {
  role       = aws_iam_role.bot_role.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# 2. Secrets Manager Read Policy for Binance Credentials
resource "aws_iam_policy" "secrets_read" {
  name        = "${var.project_name}-secrets-read-${var.environment}"
  description = "Allows bot to retrieve Binance API keys from AWS Secrets Manager or SSM Parameter Store"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "secretsmanager:GetSecretValue",
          "secretsmanager:DescribeSecret"
        ]
        Resource = "arn:aws:secretsmanager:${var.aws_region}:${data.aws_caller_identity.current.account_id}:secret:${var.project_name}/*"
      },
      {
        Effect = "Allow"
        Action = [
          "ssm:GetParameter",
          "ssm:GetParameters",
          "ssm:GetParametersByPath"
        ]
        Resource = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/*"
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "secrets_read_attach" {
  role       = aws_iam_role.bot_role.name
  policy_arn = aws_iam_policy.secrets_read.arn
}

# 3. Optional S3 Backup Bucket and Policy for SQLite Database State
resource "aws_s3_bucket" "backup_bucket" {
  #checkov:skip=CKV_AWS_18:Access logging needs a second bucket; this bucket only holds the bot's own backups
  #checkov:skip=CKV_AWS_144:Cross-region replication doubles storage cost for a rebuildable SQLite backup
  #checkov:skip=CKV_AWS_145:SSE-S3 (AES256) is used; a customer KMS key adds monthly cost
  #checkov:skip=CKV2_AWS_62:No consumer for event notifications
  count         = var.enable_s3_backup ? 1 : 0
  bucket        = "${var.project_name}-state-backups-${data.aws_caller_identity.current.account_id}"
  force_destroy = false
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backup_encryption" {
  count  = var.enable_s3_backup ? 1 : 0
  bucket = aws_s3_bucket.backup_bucket[0].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "backup_versioning" {
  count  = var.enable_s3_backup ? 1 : 0
  bucket = aws_s3_bucket.backup_bucket[0].id

  versioning_configuration {
    status = "Enabled"
  }
}

# Keep 30 days of overwritten backups so versioning does not grow without limit
resource "aws_s3_bucket_lifecycle_configuration" "backup_lifecycle" {
  count  = var.enable_s3_backup ? 1 : 0
  bucket = aws_s3_bucket.backup_bucket[0].id

  rule {
    id     = "expire-old-backup-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.backup_versioning]
}

resource "aws_s3_bucket_public_access_block" "backup_block_public" {
  count  = var.enable_s3_backup ? 1 : 0
  bucket = aws_s3_bucket.backup_bucket[0].id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_iam_policy" "s3_backup_policy" {
  count       = var.enable_s3_backup ? 1 : 0
  name        = "${var.project_name}-s3-backup-${var.environment}"
  description = "Allows bot to upload encrypted SQLite database snapshots to S3"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:GetObject",
          "s3:ListBucket"
        ]
        Resource = [
          aws_s3_bucket.backup_bucket[0].arn,
          "${aws_s3_bucket.backup_bucket[0].arn}/*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "s3_backup_attach" {
  count      = var.enable_s3_backup ? 1 : 0
  role       = aws_iam_role.bot_role.name
  policy_arn = aws_iam_policy.s3_backup_policy[0].arn
}

# 4. Instance Profile binding IAM Role to EC2
resource "aws_iam_instance_profile" "bot_profile" {
  name = "${var.project_name}-instance-profile-${var.environment}"
  role = aws_iam_role.bot_role.name
}

