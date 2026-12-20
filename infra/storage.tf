locals {
  backup_bucket_arn = "arn:aws:s3:::${var.backup_bucket_name}"
  # Every world: the world hosts share one role, so each can reach every world's namespace.
  backup_instance_ids     = local.world_ids
  backup_instance_objects = [for id in local.backup_instance_ids : "${local.backup_bucket_arn}/instances/${id}/*"]
}

resource "aws_s3_bucket" "backups" {
  bucket        = var.backup_bucket_name
  force_destroy = false
  tags          = { Name = "${var.resource_prefix}-backups", Purpose = "retained-backups" }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket                  = aws_s3_bucket.backups.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_ownership_controls" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "backups" {
  bucket = aws_s3_bucket.backups.id
  versioning_configuration {
    status = "Enabled"
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket     = aws_s3_bucket.backups.id
  depends_on = [aws_s3_bucket_versioning.backups]
  rule {
    id     = "remove-superseded-versions-and-incomplete-uploads"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 14
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
  # The family goals' readings (ADR 0012) are the only current objects that expire. Each world has its own
  # rule for its own readings prefix, so no archive, Crafty state or other key can match. Versioning turns an
  # expiry into a delete marker; the second rule clears the marker once the 14-day rule above has removed the
  # reading's last version.
  dynamic "rule" {
    for_each = toset(local.world_ids)
    content {
      id     = "expire-${rule.value}-goal-readings"
      status = "Enabled"
      filter {
        prefix = "instances/${rule.value}/readings/"
      }
      expiration {
        days = 120
      }
    }
  }
  dynamic "rule" {
    for_each = toset(local.world_ids)
    content {
      id     = "clear-${rule.value}-goal-reading-delete-markers"
      status = "Enabled"
      filter {
        prefix = "instances/${rule.value}/readings/"
      }
      expiration {
        expired_object_delete_marker = true
      }
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_policy" "backups" {
  bucket = aws_s3_bucket.backups.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [local.backup_bucket_arn, "${local.backup_bucket_arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  lifecycle {
    prevent_destroy = true
  }
}
