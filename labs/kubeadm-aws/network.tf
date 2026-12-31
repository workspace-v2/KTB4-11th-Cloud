resource "aws_vpc" "lab" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = var.name_prefix }
  lifecycle {
    precondition {
      condition     = alltrue([for az in var.availability_zones : contains(data.aws_availability_zones.available.names, az)])
      error_message = "Selected AZs must be available to this account."
    }
  }
}
resource "aws_internet_gateway" "lab" { vpc_id = aws_vpc.lab.id }
resource "aws_subnet" "lab" {
  for_each                = { for i, az in var.availability_zones : az => i }
  vpc_id                  = aws_vpc.lab.id
  availability_zone       = each.key
  cidr_block              = cidrsubnet(var.vpc_cidr, 8, each.value + 1)
  map_public_ip_on_launch = false
  tags                    = { Name = "${var.name_prefix}-${each.key}" }
}
resource "aws_route_table" "lab" { vpc_id = aws_vpc.lab.id }
resource "aws_route" "outbound" {
  route_table_id         = aws_route_table.lab.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.lab.id
}
resource "aws_route_table_association" "lab" {
  for_each       = aws_subnet.lab
  subnet_id      = each.value.id
  route_table_id = aws_route_table.lab.id
}
resource "aws_security_group" "role" {
  for_each    = toset(["control", "worker", "data", "api-lb", "app-lb"])
  name        = "${var.name_prefix}-${each.key}"
  description = "Isolated StockSpoon lab ${each.key}"
  vpc_id      = aws_vpc.lab.id
}
locals {
  internal_rules = merge(
    { for pair in setproduct(["control", "worker", "data"], ["control"]) : "api-client-${pair[0]}" => { dst = "api-lb", src = pair[0], protocol = "tcp", from = 6443, to = 6443 } },
    { api = { dst = "control", src = "api-lb", protocol = "tcp", from = 6443, to = 6443 }, etcd = { dst = "control", src = "control", protocol = "tcp", from = 2379, to = 2380 }, ingress = { dst = "worker", src = "app-lb", protocol = "tcp", from = 32080, to = 32080 } },
    { for role in ["control", "worker"] : "api-direct-${role}" => { dst = "control", src = role, protocol = "tcp", from = 6443, to = 6443 } },
    { for role in ["control", "worker"] : "kubelet-${role}" => { dst = role, src = "control", protocol = "tcp", from = 10250, to = 10250 } },
    { for pair in setproduct(["control", "worker"], ["control", "worker"]) : "vxlan-${pair[0]}-${pair[1]}" => { dst = pair[0], src = pair[1], protocol = "udp", from = 8472, to = 8472 } },
    { for port in [3306, 6379, 5432, 8812, 9000] : "data-${port}" => { dst = "data", src = "worker", protocol = "tcp", from = port, to = port } }
  )
}
resource "aws_vpc_security_group_ingress_rule" "internal" {
  for_each                     = local.internal_rules
  security_group_id            = aws_security_group.role[each.value.dst].id
  referenced_security_group_id = aws_security_group.role[each.value.src].id
  ip_protocol                  = each.value.protocol
  from_port                    = each.value.from
  to_port                      = each.value.to
}
resource "aws_vpc_security_group_ingress_rule" "client" {
  for_each          = var.client_cidrs
  security_group_id = aws_security_group.role["app-lb"].id
  cidr_ipv4         = each.value
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}
resource "aws_vpc_security_group_egress_rule" "outbound" {
  for_each          = aws_security_group.role
  security_group_id = each.value.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}
