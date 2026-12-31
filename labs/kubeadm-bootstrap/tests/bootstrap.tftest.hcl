mock_provider "aws" {
  mock_data "aws_route53_zone" { defaults = { name = "pattie.cloud.", private_zone = false } }
  mock_data "aws_iam_openid_connect_provider" { defaults = { url = "token.actions.githubusercontent.com" } }
  mock_resource "aws_acm_certificate" {
    defaults = { arn = "arn:aws:acm:ap-northeast-2:123456789012:certificate/00000000-0000-0000-0000-000000000000", domain_validation_options = [{ domain_name = "stockspoon-lab.pattie.cloud", resource_record_name = "_mock.stockspoon-lab.pattie.cloud", resource_record_type = "CNAME", resource_record_value = "_mock.acm-validations.aws." }] }
  }
}
variables {
  expected_account_id = "123456789012"
  hosted_zone_id      = "ZTESTONLY"
  oidc_provider_arn   = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
}
run "protected_state_and_roles" {
  command = plan
  assert {
    condition     = aws_kms_key.join.bypass_policy_lockout_safety_check == false
    error_message = "New keys must never bypass policy lockout safety. Imported request-only defaults are not live key drift."
  }
  assert {
    condition     = jsondecode(aws_iam_role.cd["plan"].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == "repo:workspace-v2@350646484/KTB4-11th-Cloud@1463372368:ref:refs/heads/main" && jsondecode(aws_iam_role.cd["apply"].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == "repo:workspace-v2@350646484/KTB4-11th-Cloud@1463372368:environment:stockspoon-kubeadm-apply"
    error_message = "Trust must pin the observed immutable owner/repository IDs and exact branch/environment."
  }
  assert {
    condition     = !aws_s3_bucket.state.force_destroy && aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled" && aws_s3_bucket_public_access_block.state.block_public_policy
    error_message = "State must be versioned, retained and private."
  }
  assert {
    condition     = length(aws_iam_role.cd) == 3 && length(aws_iam_policy.node_boundary) == 3
    error_message = "Split plan/apply/cleanup and control/worker/data boundaries."
  }
  assert {
    condition     = !strcontains(aws_iam_policy.node_boundary["worker"].policy, local.param_arns.control) && !strcontains(aws_iam_policy.node_boundary["data"].policy, "kms:Decrypt")
    error_message = "Worker/data must never obtain the CP envelope/key."
  }
  assert {
    condition     = strcontains(aws_iam_role.cd["apply"].assume_role_policy, "environment:stockspoon-kubeadm-apply") && !strcontains(aws_iam_role_policy.cd["plan"].policy, "ec2:RunInstances") && !strcontains(aws_iam_role_policy.cd["cleanup"].policy, "s3:DeleteBucket")
    error_message = "OIDC subject and read/cleanup permissions must stay scoped."
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.cd["apply"].policy, "iam:TagRole") && strcontains(aws_iam_role_policy.cd["apply"].policy, "iam:TagInstanceProfile") && !strcontains(aws_iam_role_policy.cd["plan"].policy, "iam:TagRole") && !strcontains(aws_iam_role_policy.cd["cleanup"].policy, "iam:TagRole")
    error_message = "Only apply may tag the pinned node identities."
  }
  assert {
    condition     = anytrue([for statement in jsondecode(aws_iam_role_policy.cd["apply"].policy).Statement : contains(statement.Action, "ec2:CreateSubnet") && try(statement.Condition.StringEquals["ec2:ResourceTag/Project"], "") == local.prefix]) && anytrue([for statement in jsondecode(aws_iam_role_policy.cd["apply"].policy).Statement : contains(statement.Action, "ec2:RunInstances") && try(statement.Resource, "") == "arn:aws:ec2:ap-northeast-2::image/${var.node_ami_id}"])
    error_message = "Existing VPC authorization and the exact verified AMI must remain pinned."
  }
  assert {
    condition     = alltrue([for r in aws_iam_role_policy.cd : strcontains(r.policy, "ec2:GetSecurityGroupsForVpc")]) && strcontains(aws_iam_role_policy.cd["apply"].policy, "ec2:ValidateSecurityGroupQuotasForInterface") && !strcontains(aws_iam_role_policy.cd["plan"].policy, "ec2:ValidateSecurityGroupQuotasForInterface")
    error_message = "Read access remains lab-scoped and only apply may validate launch SG quotas."
  }
  assert {
    condition     = anytrue([for statement in jsondecode(aws_iam_role_policy.cd["apply"].policy).Statement : contains(statement.Action, "ec2:AuthorizeSecurityGroupIngress") && try(statement.Condition.StringEquals["aws:RequestTag/Project"], "") == local.prefix && try(statement.Resource, "") == "arn:aws:ec2:ap-northeast-2:${local.account}:security-group-rule/*"])
    error_message = "New SG-rule authorization must be separate from existing SG ResourceTag checks."
  }
  assert {
    condition     = alltrue([for r in aws_iam_role_policy.cd : length(r.policy) < 10240]) && alltrue([for p in aws_iam_policy.node_boundary : length(p.policy) < 6144])
    error_message = "Respect IAM inline/managed policy size limits."
  }
}
run "reject_unapproved_domain" {
  command = plan
  variables { lab_domain = "api.pattie.cloud" }
  expect_failures = [var.lab_domain]
}
run "reject_other_oidc_account" {
  command = plan
  variables { oidc_provider_arn = "arn:aws:iam::999999999999:oidc-provider/token.actions.githubusercontent.com" }
  expect_failures = [aws_iam_role.cd]
}
