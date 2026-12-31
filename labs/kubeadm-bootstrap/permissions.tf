variable "node_ami_id" {
  description = "Canonical Ubuntu ARM64 image independently verified for this isolated lab."
  type        = string
  default     = "ami-07aaa4c77439f967c"
  validation {
    condition     = can(regex("^ami-[0-9a-f]{17}$", var.node_ami_id))
    error_message = "Pin the reviewed public Canonical ARM64 AMI."
  }
}
locals {
  agent_actions = ["ssm:DescribeAssociation", "ssm:GetDeployablePatchSnapshotForInstance", "ssm:GetDocument", "ssm:DescribeDocument", "ssm:GetManifest", "ssm:ListAssociations", "ssm:ListInstanceAssociations", "ssm:PutComplianceItems", "ssm:PutConfigurePackageResult", "ssm:PutInventory", "ssm:UpdateAssociationStatus", "ssm:UpdateInstanceAssociationStatus", "ssm:UpdateInstanceInformation", "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel", "ec2messages:AcknowledgeMessage", "ec2messages:DeleteMessage", "ec2messages:FailMessage", "ec2messages:GetEndpoint", "ec2messages:GetMessages", "ec2messages:SendReply"]
  node_statements = { for role in local.node_roles : role => concat([
    { Effect = "Allow", Action = local.agent_actions, Resource = "*" },
    { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
    { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"], Resource = "arn:aws:ecr:ap-northeast-2:${local.account}:repository/${local.prefix}/*" }
    ], [for statement in [
      { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = lookup(local.param_arns, role, "unused") },
      { Effect = "Allow", Action = role == "control" ? ["kms:Encrypt", "kms:Decrypt"] : ["kms:Decrypt"], Resource = "arn:aws:kms:ap-northeast-2:${local.account}:key/*", Condition = { StringEquals = { "kms:ViaService" = "ssm.ap-northeast-2.amazonaws.com", "kms:EncryptionContext:PARAMETER_ARN" = role == "control" ? values(local.param_arns) : [local.param_arns.worker] }, "ForAnyValue:StringEquals" = { "kms:ResourceAliases" = ["alias/${local.prefix}-join"] } } }
      ] : statement if role != "data"], [for statement in [
      { Effect = "Allow", Action = ["ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters"], Resource = values(local.param_arns) }
  ] : statement if role == "control"]) }
  read_statements = [
    { Effect = "Allow", Action = ["ec2:GetSecurityGroupsForVpc"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:vpc/*", Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["ec2:Describe*", "elasticloadbalancing:Describe*"], Resource = "*" },
    { Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:GetInstanceProfile", "iam:GetPolicy", "iam:GetPolicyVersion"], Resource = ["arn:aws:iam::${local.account}:role/${local.prefix}-node-*", "arn:aws:iam::${local.account}:instance-profile/${local.prefix}-node-*", "arn:aws:iam::${local.account}:policy/${local.prefix}-*-boundary"] },
    { Effect = "Allow", Action = ["ecr:ListImages", "ecr:DescribeRepositories", "ecr:ListTagsForResource", "ecr:GetLifecyclePolicy", "ecr:GetRepositoryPolicy"], Resource = "arn:aws:ecr:ap-northeast-2:${local.account}:repository/${local.prefix}/*" },
    { Effect = "Allow", Action = ["route53:GetHostedZone", "route53:ListResourceRecordSets"], Resource = "arn:aws:route53:::hostedzone/${var.hosted_zone_id}" },
    { Effect = "Allow", Action = ["route53:GetChange"], Resource = "arn:aws:route53:::change/*" },
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetEncryptionConfiguration", "s3:GetBucketPublicAccessBlock"], Resource = local.bucket_arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${local.bucket_arn}/${local.state_key}", "${local.bucket_arn}/bootstrap/outputs.json", "${local.bucket_arn}/reviews/*"] },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${local.bucket_arn}/${local.state_key}.tflock" }
  ]
  mutation_statements = [
    { Effect = "Allow", Action = ["ec2:AuthorizeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupEgress"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:security-group-rule/*", Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["ec2:ValidateSecurityGroupQuotasForInterface"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:security-group/*", Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["iam:TagRole"], Resource = [for role in local.node_roles : "arn:aws:iam::${local.account}:role/${local.prefix}-node-${role}"], Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix }, "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Project", "Owner", "Issue", "ExpiresAt", "ManagedBy", "Environment"] }, Null = { "aws:TagKeys" = "false" } } },
    { Effect = "Allow", Action = ["iam:TagInstanceProfile"], Resource = [for role in local.node_roles : "arn:aws:iam::${local.account}:instance-profile/${local.prefix}-node-${role}"], Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix }, "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Project", "Owner", "Issue", "ExpiresAt", "ManagedBy", "Environment"] }, Null = { "aws:TagKeys" = "false" } } },
    { Effect = "Allow", Action = ["ec2:CreateVpc", "ec2:CreateSubnet", "ec2:CreateSecurityGroup", "ec2:CreateRouteTable", "ec2:CreateInternetGateway", "ec2:CreateVolume"], Resource = "*", Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix } } },
    # Parent VPC checks do not carry tags requested for the new child resource.
    { Effect = "Allow", Action = ["ec2:CreateSubnet", "ec2:CreateSecurityGroup", "ec2:CreateRouteTable"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:vpc/*", Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    # RunInstances independently authorizes existing dependencies and new resources.
    { Effect = "Allow", Action = ["ec2:RunInstances"], Resource = ["arn:aws:ec2:ap-northeast-2:${local.account}:instance/*", "arn:aws:ec2:ap-northeast-2:${local.account}:volume/*"], Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["ec2:RunInstances"], Resource = "arn:aws:ec2:ap-northeast-2::image/${var.node_ami_id}" },
    { Effect = "Allow", Action = ["ec2:RunInstances"], Resource = ["arn:aws:ec2:ap-northeast-2:${local.account}:subnet/*", "arn:aws:ec2:ap-northeast-2:${local.account}:security-group/*"], Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    # The primary ENI is not separately tagged by RunInstances. Its subnet must also pass the lab-tag check above.
    { Effect = "Allow", Action = ["ec2:RunInstances"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:network-interface/*", Condition = { ArnLike = { "ec2:Subnet" = "arn:aws:ec2:ap-northeast-2:${local.account}:subnet/*" } } },
    { Effect = "Allow", Action = ["ec2:CreateTags"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:*/*", Condition = { StringEquals = { "aws:RequestTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["ec2:ModifyVpcAttribute", "ec2:ModifySubnetAttribute", "ec2:ModifyInstanceAttribute", "ec2:ModifyInstanceCreditSpecification", "ec2:AttachInternetGateway", "ec2:AttachVolume", "ec2:CreateRoute", "ec2:AssociateRouteTable", "ec2:AuthorizeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupEgress", "ec2:ModifySecurityGroupRules"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:*/*", Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["elasticloadbalancing:CreateLoadBalancer", "elasticloadbalancing:CreateTargetGroup", "elasticloadbalancing:CreateListener", "elasticloadbalancing:ModifyLoadBalancerAttributes", "elasticloadbalancing:ModifyTargetGroup", "elasticloadbalancing:ModifyTargetGroupAttributes", "elasticloadbalancing:AddTags", "elasticloadbalancing:RegisterTargets", "elasticloadbalancing:ModifyListener", "elasticloadbalancing:SetSecurityGroups", "elasticloadbalancing:SetSubnets"], Resource = ["arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:loadbalancer/*/${local.prefix}-*/*", "arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:targetgroup/${local.prefix}-*/*", "arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:listener/*/${local.prefix}-*/*/*"] },
    { Effect = "Allow", Action = ["ecr:CreateRepository", "ecr:TagResource", "ecr:PutImageTagMutability", "ecr:PutImageScanningConfiguration"], Resource = "arn:aws:ecr:ap-northeast-2:${local.account}:repository/${local.prefix}/*" },
    { Effect = "Allow", Action = ["iam:CreateInstanceProfile", "iam:AddRoleToInstanceProfile"], Resource = "arn:aws:iam::${local.account}:instance-profile/${local.prefix}-node-*" },
    { Effect = "Allow", Action = ["iam:PassRole"], Resource = "arn:aws:iam::${local.account}:role/${local.prefix}-node-*", Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } } },
    { Effect = "Allow", Action = ["iam:AttachRolePolicy"], Resource = "arn:aws:iam::${local.account}:role/${local.prefix}-node-*", Condition = { ArnLike = { "iam:PolicyARN" = "arn:aws:iam::${local.account}:policy/${local.prefix}-*-boundary" } } },
    { Effect = "Allow", Action = ["route53:ChangeResourceRecordSets"], Resource = "arn:aws:route53:::hostedzone/${var.hosted_zone_id}", Condition = { "ForAllValues:StringEquals" = { "route53:ChangeResourceRecordSetsNormalizedRecordNames" = [var.lab_domain], "route53:ChangeResourceRecordSetsRecordTypes" = ["A"] } } }
  ]
  deletion_statements = [
    { Effect = "Allow", Action = ["ec2:TerminateInstances", "ec2:DeleteVolume", "ec2:DetachVolume", "ec2:DeleteSubnet", "ec2:DeleteVpc", "ec2:DeleteSecurityGroup", "ec2:DeleteRouteTable", "ec2:DisassociateRouteTable", "ec2:DeleteRoute", "ec2:DetachInternetGateway", "ec2:DeleteInternetGateway", "ec2:RevokeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress"], Resource = "arn:aws:ec2:ap-northeast-2:${local.account}:*/*", Condition = { StringEquals = { "ec2:ResourceTag/Project" = local.prefix } } },
    { Effect = "Allow", Action = ["elasticloadbalancing:DeleteLoadBalancer", "elasticloadbalancing:DeleteTargetGroup", "elasticloadbalancing:DeleteListener", "elasticloadbalancing:DeregisterTargets"], Resource = ["arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:loadbalancer/*/${local.prefix}-*/*", "arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:targetgroup/${local.prefix}-*/*", "arn:aws:elasticloadbalancing:ap-northeast-2:${local.account}:listener/*/${local.prefix}-*/*/*"] },
    { Effect = "Allow", Action = ["iam:DeleteRole", "iam:DeleteRolePermissionsBoundary", "iam:DetachRolePolicy", "iam:DeleteInstanceProfile", "iam:RemoveRoleFromInstanceProfile"], Resource = ["arn:aws:iam::${local.account}:role/${local.prefix}-node-*", "arn:aws:iam::${local.account}:instance-profile/${local.prefix}-node-*"] },
    { Effect = "Allow", Action = ["ecr:DeleteRepository", "ecr:BatchDeleteImage"], Resource = "arn:aws:ecr:ap-northeast-2:${local.account}:repository/${local.prefix}/*" },
    { Effect = "Allow", Action = ["ssm:DeleteParameter", "ssm:DeleteParameters"], Resource = values(local.param_arns) },
    { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${local.bucket_arn}/${local.state_key}" },
    { Effect = "Allow", Action = ["route53:ChangeResourceRecordSets"], Resource = "arn:aws:route53:::hostedzone/${var.hosted_zone_id}", Condition = { "ForAllValues:StringEquals" = { "route53:ChangeResourceRecordSetsNormalizedRecordNames" = [var.lab_domain], "route53:ChangeResourceRecordSetsRecordTypes" = ["A"], "route53:ChangeResourceRecordSetsActions" = ["DELETE"] } } }
  ]
}
resource "aws_iam_policy" "node_boundary" {
  for_each = local.node_roles
  name     = "${local.prefix}-${each.key}-boundary"
  policy   = jsonencode({ Version = "2012-10-17", Statement = local.node_statements[each.key] })
}
resource "aws_iam_role_policy" "cd" {
  for_each = local.roles
  name     = "${local.prefix}-${each.key}"
  role     = aws_iam_role.cd[each.key].name
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.read_statements,
    each.key == "plan" ? [{ Effect = "Allow", Action = ["s3:PutObject"], Resource = "${local.bucket_arn}/reviews/*" }] : [],
    [for statement in local.mutation_statements : statement if each.key == "apply"],
    [for statement in local.deletion_statements : statement if each.key != "plan"],
    each.key != "apply" ? [] : [for role in local.node_roles : { Effect = "Allow", Action = ["iam:CreateRole", "iam:PutRolePermissionsBoundary"], Resource = "arn:aws:iam::${local.account}:role/${local.prefix}-node-${role}", Condition = { ArnEquals = { "iam:PermissionsBoundary" = "arn:aws:iam::${local.account}:policy/${local.prefix}-${role}-boundary" } } }]
  ) })
}
