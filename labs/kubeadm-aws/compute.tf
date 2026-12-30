locals {
  bootstrap = { for key, node in local.nodes : key => join("\n", [
    "#!/bin/bash", "set -euo pipefail",
    "export LAB_NODE_NAME='${var.name_prefix}-${key}'",
    "export LAB_ROLE='${node.role}'",
    "export LAB_ACCOUNT_ID='${var.expected_account_id}'",
    file("${path.module}/scripts/prepare-node.sh"),
    "install -d -m 0755 /usr/local/lib/stockspoon-lab",
    "printf '%s' '${filebase64("${path.module}/scripts/cluster.py")}' | base64 -d > /usr/local/lib/stockspoon-lab/cluster.py",
    "chmod 0755 /usr/local/lib/stockspoon-lab/cluster.py"
  ]) }
}
resource "aws_iam_role" "node" {
  name               = "${var.name_prefix}-node"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ec2.amazonaws.com" } }] })
}
resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}
resource "aws_iam_role_policy" "registry" {
  name = "${var.name_prefix}-registry-pull"
  role = aws_iam_role.node.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
    { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"], Resource = [for r in aws_ecr_repository.lab : r.arn] },
    { Effect = "Deny", Action = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"], Resource = "*" }
  ] })
}
resource "aws_iam_instance_profile" "node" {
  name = "${var.name_prefix}-node"
  role = aws_iam_role.node.name
}
resource "aws_ecr_repository" "lab" {
  for_each             = toset(["backend", "market-http"])
  name                 = "${var.name_prefix}/${each.key}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false
  image_scanning_configuration { scan_on_push = true }
  encryption_configuration { encryption_type = "AES256" }
}
resource "aws_instance" "node" {
  for_each                    = local.nodes
  ami                         = data.aws_ami.node.id
  instance_type               = each.value.type
  availability_zone           = each.value.az
  subnet_id                   = aws_subnet.lab[each.value.az].id
  associate_public_ip_address = true
  vpc_security_group_ids      = [aws_security_group.role[each.value.role].id]
  iam_instance_profile        = aws_iam_instance_profile.node.name
  user_data_replace_on_change = true
  user_data                   = local.bootstrap[each.key]
  lifecycle {
    precondition {
      condition     = length(local.bootstrap[each.key]) < 16384
      error_message = "EC2 raw user-data exceeds 16KiB; do not silently truncate bootstrap."
    }
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  credit_specification { cpu_credits = "standard" }
  root_block_device {
    encrypted             = true
    volume_type           = "gp3"
    volume_size           = each.value.disk
    delete_on_termination = true
    tags                  = local.tags
  }
  tags       = { Name = "${var.name_prefix}-${each.key}", KubeRole = each.value.role }
  depends_on = [aws_route.outbound, aws_route_table_association.lab, aws_iam_role_policy_attachment.ssm, aws_iam_role_policy.registry]
}
resource "aws_ebs_volume" "data" {
  availability_zone = var.availability_zones[0]
  size              = 40
  type              = "gp3"
  encrypted         = true
  tags              = { Name = "${var.name_prefix}-data" }
}
resource "aws_volume_attachment" "data" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data.id
  instance_id = aws_instance.node["data"].id
}
