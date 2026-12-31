terraform {
  required_version = "~> 1.16.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.65.0" }
  }
}
provider "aws" {
  region              = "ap-northeast-2"
  allowed_account_ids = [var.expected_account_id]
  default_tags { tags = { Project = var.name_prefix, Component = "bootstrap", Issue = "27", ManagedBy = "Terraform" } }
}
variable "expected_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_account_id))
    error_message = "Explicit selected lab account required."
  }
}
variable "name_prefix" {
  type    = string
  default = "stockspoon-lab25"
  validation {
    condition     = var.name_prefix == "stockspoon-lab25"
    error_message = "Bootstrap is scoped to this reviewed lab namespace."
  }
}
variable "hosted_zone_id" { type = string }
variable "oidc_provider_arn" { type = string }
variable "lab_domain" {
  type    = string
  default = "stockspoon-lab.pattie.cloud"
  validation {
    condition     = var.lab_domain == "stockspoon-lab.pattie.cloud"
    error_message = "Only the explicitly approved dedicated domain is accepted."
  }
}
locals {
  account               = var.expected_account_id
  prefix                = var.name_prefix
  github_subject_prefix = "repo:workspace-v2@350646484/KTB4-11th-Cloud@1463372368"
  bucket                = "${local.prefix}-state-${local.account}"
  bucket_arn            = "arn:aws:s3:::${local.bucket}"
  state_key             = "kubeadm/terraform.tfstate"
  roles                 = toset(["plan", "apply", "cleanup"])
  node_roles            = toset(["control", "worker", "data"])
  parameters            = { control = "/${local.prefix}/join/control", worker = "/${local.prefix}/join/worker" }
  param_arns            = { for k, p in local.parameters : k => "arn:aws:ssm:ap-northeast-2:${local.account}:parameter${p}" }
}
data "aws_route53_zone" "lab" {
  zone_id      = var.hosted_zone_id
  private_zone = false
}
data "aws_iam_openid_connect_provider" "github" { arn = var.oidc_provider_arn }
resource "aws_s3_bucket" "state" {
  bucket        = local.bucket
  force_destroy = false
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = trimsuffix(data.aws_route53_zone.lab.name, ".") == "pattie.cloud" && !data.aws_route53_zone.lab.private_zone
      error_message = "Use the explicitly reviewed public pattie.cloud zone."
    }
  }
}
resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration { status = "Enabled" }
}
resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}
resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Sid = "TLSOnly", Effect = "Deny", Principal = "*", Action = "s3:*", Resource = [local.bucket_arn, "${local.bucket_arn}/*"], Condition = { Bool = { "aws:SecureTransport" = "false" } } }] })
}
resource "aws_kms_key" "join" {
  bypass_policy_lockout_safety_check = false
  description                        = "Role-separated temporary kubeadm SecureString envelopes"
  deletion_window_in_days            = 7
  enable_key_rotation                = true
  policy                             = jsonencode({ Version = "2012-10-17", Statement = [{ Sid = "AccountIAMDelegation", Effect = "Allow", Principal = { AWS = "arn:aws:iam::${local.account}:root" }, Action = "kms:*", Resource = "*" }] })
  lifecycle {
    prevent_destroy = true
    # Provider6.65 cannot read these request-only values after import; its own
    # import tests ignore both. Live policy, rotation and tags remain managed.
    # CD IAM independently restricts PutKeyPolicy to bypass=false.
    ignore_changes = [bypass_policy_lockout_safety_check, deletion_window_in_days]
  }
}
resource "aws_kms_alias" "join" {
  name          = "alias/${local.prefix}-join"
  target_key_id = aws_kms_key.join.key_id
}
resource "aws_acm_certificate" "lab" {
  domain_name       = var.lab_domain
  validation_method = "DNS"
  lifecycle { create_before_destroy = true }
}
resource "aws_route53_record" "validation" {
  zone_id         = var.hosted_zone_id
  name            = one(aws_acm_certificate.lab.domain_validation_options).resource_record_name
  type            = "CNAME"
  ttl             = 60
  records         = [one(aws_acm_certificate.lab.domain_validation_options).resource_record_value]
  allow_overwrite = false
}
resource "aws_acm_certificate_validation" "lab" {
  certificate_arn         = aws_acm_certificate.lab.arn
  validation_record_fqdns = [aws_route53_record.validation.fqdn]
}
resource "aws_iam_role" "cd" {
  for_each = local.roles
  name     = "${local.prefix}-cd-${each.key}"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Federated = var.oidc_provider_arn }, Action = "sts:AssumeRoleWithWebIdentity", Condition = { StringEquals = {
    "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com",
    "token.actions.githubusercontent.com:sub" = each.key == "plan" ? "${local.github_subject_prefix}:ref:refs/heads/main" : "${local.github_subject_prefix}:environment:stockspoon-kubeadm-${each.key}"
  } } }] })
  max_session_duration = 3600
  lifecycle {
    precondition {
      condition     = endswith(var.oidc_provider_arn, ":oidc-provider/token.actions.githubusercontent.com") && split(":", var.oidc_provider_arn)[4] == local.account
      error_message = "Use this account's existing GitHub OIDC provider; do not modify another issuer."
    }
  }
}
output "manifest" {
  value = {
    account_id      = local.account
    bucket          = local.bucket
    state_key       = local.state_key
    region          = "ap-northeast-2"
    domain          = var.lab_domain
    hosted_zone_id  = var.hosted_zone_id
    certificate_arn = aws_acm_certificate_validation.lab.certificate_arn
    join_key_alias  = aws_kms_alias.join.name
    role_arns       = { for k, r in aws_iam_role.cd : k => r.arn }
    node_boundaries = { for k, p in aws_iam_policy.node_boundary : k => p.arn }
  }
}
resource "aws_s3_bucket_lifecycle_configuration" "reviews" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "short-lived-private-reviews"
    status = "Enabled"
    filter { prefix = "reviews/" }
    expiration { days = 1 }
    noncurrent_version_expiration { noncurrent_days = 1 }
  }
}
