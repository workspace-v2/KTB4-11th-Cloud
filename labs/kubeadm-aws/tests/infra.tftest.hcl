mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["ap-northeast-2a", "ap-northeast-2b", "ap-northeast-2c", "ap-northeast-2d"] }
  }
  mock_data "aws_ami" {
    defaults = { id = "ami-0123456789abcdef0", architecture = "arm64" }
  }
  mock_resource "aws_vpc" {
    defaults = { id = "vpc-0123456789abcdef0" }
  }
  mock_resource "aws_security_group" {
    defaults = { id = "sg-0123456789abcdef0" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:123456789012:targetgroup/lab/0123456789abcdef" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:123456789012:loadbalancer/net/lab/0123456789abcdef", dns_name = "lab.elb.ap-northeast-2.amazonaws.com" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:ap-northeast-2:123456789012:repository/lab", repository_url = "123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/lab" }
  }
}
variables {
  expected_account_id = "123456789012"
  ami_id              = "ami-0123456789abcdef0"
  availability_zones  = ["ap-northeast-2a", "ap-northeast-2b", "ap-northeast-2c"]
  expires_at          = "2030-01-01T00:00:00Z"
  owner               = "offline-test"
}
run "isolated_layout" {
  command = plan
  assert {
    condition     = length(aws_instance.node) == 7 && length(aws_subnet.lab) == 3
    error_message = "Expected six Kubernetes nodes and one isolated datastore across three AZs."
  }
  assert {
    condition     = length([for n in local.nodes : n if n.role == "control"]) == 3 && length([for n in local.nodes : n if n.role == "worker"]) == 3
    error_message = "CP and worker counts must stay 3/3."
  }
  assert {
    condition     = aws_lb.api.internal && !aws_lb.app.internal && !aws_lb_target_group.api.preserve_client_ip
    error_message = "API must be private and avoid NLB self-connect hairpin."
  }
  assert {
    condition     = length(aws_lb_listener.https) == 0 && length(aws_vpc_security_group_ingress_rule.client) == 0 && !output.authenticated_app_routing_enabled
    error_message = "No certificate/client input must remain closed."
  }
  assert {
    condition     = alltrue([for n in aws_instance.node : n.metadata_options[0].http_tokens == "required" && n.metadata_options[0].http_put_response_hop_limit == 1 && n.credit_specification[0].cpu_credits == "standard" && n.root_block_device[0].encrypted])
    error_message = "Require IMDSv2, encrypted volumes and explicit standard credits."
  }
  assert {
    condition     = alltrue([for r in local.internal_rules : r.from != 22]) && alltrue([for r in aws_ecr_repository.lab : r.image_tag_mutability == "IMMUTABLE"])
    error_message = "No SSH ingress; dedicated registry tags must be immutable."
  }
}
run "reject_public_clients" {
  command = plan
  variables { client_cidrs = ["0.0.0.0/0"] }
  expect_failures = [var.client_cidrs]
}
run "reject_shared_zones" {
  command = plan
  variables { availability_zones = ["ap-northeast-2a", "ap-northeast-2a", "ap-northeast-2c"] }
  expect_failures = [var.availability_zones]
}
run "reject_service_overlap" {
  command = plan
  variables { vpc_cidr = "10.97.0.0/16" }
  expect_failures = [var.vpc_cidr]
}
run "reject_wrong_certificate_account" {
  command = plan
  variables { certificate_arn = "arn:aws:acm:ap-northeast-2:999999999999:certificate/01234567-abcd-1234-abcd-0123456789ab" }
  expect_failures = [aws_lb_listener.https]
}
run "tls_alias_only_for_reviewed_domain" {
  command = plan
  variables {
    hosted_zone_id  = "ZTESTONLY"
    client_cidrs    = ["198.51.100.7/32"]
    certificate_arn = "arn:aws:acm:ap-northeast-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }
  assert {
    condition     = length(aws_lb_listener.https) == 1 && length(aws_route53_record.app) == 1 && aws_route53_record.app[0].name == "stockspoon-lab.pattie.cloud" && !aws_route53_record.app[0].allow_overwrite
    error_message = "Only the dedicated TLS alias is prepared; no overwrite or HTTP fallback."
  }
}
