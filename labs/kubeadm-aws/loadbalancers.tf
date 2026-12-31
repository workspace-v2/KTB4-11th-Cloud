resource "aws_lb" "api" {
  name                             = "${var.name_prefix}-api"
  internal                         = true
  load_balancer_type               = "network"
  subnets                          = [for s in aws_subnet.lab : s.id]
  security_groups                  = [aws_security_group.role["api-lb"].id]
  enable_cross_zone_load_balancing = true
  enable_deletion_protection       = false
}
resource "aws_lb_target_group" "api" {
  name               = "${var.name_prefix}-api"
  vpc_id             = aws_vpc.lab.id
  port               = 6443
  protocol           = "TCP"
  target_type        = "instance"
  preserve_client_ip = false
  health_check {
    protocol            = "TCP"
    port                = "traffic-port"
    interval            = 10
    healthy_threshold   = 2
    unhealthy_threshold = 2
  }
}
resource "aws_lb_target_group_attachment" "api" {
  for_each         = { for k, v in local.nodes : k => v if v.role == "control" }
  target_group_arn = aws_lb_target_group.api.arn
  target_id        = aws_instance.node[each.key].id
  port             = 6443
}
resource "aws_lb_listener" "api" {
  load_balancer_arn = aws_lb.api.arn
  port              = 6443
  protocol          = "TCP"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}
resource "aws_lb" "app" {
  name                       = "${var.name_prefix}-app"
  internal                   = false
  load_balancer_type         = "application"
  subnets                    = [for s in aws_subnet.lab : s.id]
  security_groups            = [aws_security_group.role["app-lb"].id]
  idle_timeout               = 120
  enable_deletion_protection = false
}
resource "aws_lb_target_group" "app" {
  name                 = "${var.name_prefix}-app"
  vpc_id               = aws_vpc.lab.id
  port                 = 32080
  protocol             = "HTTP"
  target_type          = "instance"
  deregistration_delay = 30
  health_check {
    path    = "/ping"
    matcher = "200"
  }
}
resource "aws_lb_target_group_attachment" "app" {
  for_each         = { for k, v in local.nodes : k => v if v.role == "worker" }
  target_group_arn = aws_lb_target_group.app.arn
  target_id        = aws_instance.node[each.key].id
  port             = 32080
}
resource "aws_lb_listener" "https" {
  count             = var.certificate_arn == null ? 0 : 1
  load_balancer_arn = aws_lb.app.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.certificate_arn
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
  lifecycle {
    precondition {
      condition     = var.certificate_arn == null ? true : split(":", var.certificate_arn)[4] == var.expected_account_id
      error_message = "The certificate must belong to the selected lab account."
    }
  }
}
output "node_ids" { value = { for name, node in aws_instance.node : name => node.id } }
output "node_private_ips" { value = { for name, node in aws_instance.node : name => node.private_ip } }
output "api_endpoint" { value = "${aws_lb.api.dns_name}:6443" }
output "registry_urls" { value = { for name, repo in aws_ecr_repository.lab : name => repo.repository_url } }
output "authenticated_app_routing_enabled" { value = var.certificate_arn != null && length(var.client_cidrs) > 0 }
resource "aws_route53_record" "app" {
  count           = var.certificate_arn != null && var.hosted_zone_id != null ? 1 : 0
  zone_id         = var.hosted_zone_id
  name            = "stockspoon-lab.pattie.cloud"
  type            = "A"
  allow_overwrite = false
  alias {
    name                   = aws_lb.app.dns_name
    zone_id                = aws_lb.app.zone_id
    evaluate_target_health = true
  }
}
