variable "expected_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_account_id))
    error_message = "Provide the explicitly selected 12-digit lab account."
  }
}
variable "ami_id" {
  type = string
  validation {
    condition     = can(regex("^ami-[0-9a-f]{17}$", var.ami_id))
    error_message = "Pin an approved Canonical Ubuntu 24.04 ARM64 AMI ID."
  }
}
variable "availability_zones" {
  type = list(string)
  validation {
    condition     = length(var.availability_zones) == 3 && length(toset(var.availability_zones)) == 3 && alltrue([for az in var.availability_zones : can(regex("^ap-northeast-2[a-d]$", az))])
    error_message = "Select exactly three distinct Seoul standard AZs."
  }
}
variable "owner" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,32}$", var.owner))
    error_message = "Owner must be a non-sensitive short identifier."
  }
}
variable "expires_at" {
  type = string
  validation {
    condition     = can(formatdate("YYYY-MM-DD", var.expires_at))
    error_message = "Provide an RFC3339 expiry; a tag is not automatic cleanup."
  }
}
variable "name_prefix" {
  type    = string
  default = "stockspoon-lab25"
  validation {
    condition     = can(regex("^stockspoon-lab[0-9a-z-]{1,8}$", var.name_prefix))
    error_message = "Use an explicit stockspoon-lab prefix of at most 22 characters."
  }
}
variable "vpc_cidr" {
  type    = string
  default = "10.240.0.0/16"
  validation {
    condition     = contains(["10.240.0.0/16", "10.241.0.0/16", "10.242.0.0/16"], var.vpc_cidr)
    error_message = "Choose a private /16 distinct from pod/service ranges; inventory overlap must also be checked."
  }
}
variable "client_cidrs" {
  type    = set(string)
  default = []
  validation {
    condition     = length(var.client_cidrs) <= 5 && alltrue([for cidr in var.client_cidrs : can(cidrnetmask(cidr)) && endswith(cidr, "/32")])
    error_message = "Only explicitly approved IPv4 /32 experiment clients; empty means closed."
  }
}
variable "certificate_arn" {
  type     = string
  default  = null
  nullable = true
  validation {
    condition     = var.certificate_arn == null ? true : can(regex("^arn:aws:acm:ap-northeast-2:[0-9]{12}:certificate/[0-9a-f-]+$", var.certificate_arn))
    error_message = "Use a reviewed Seoul ACM certificate; omit to keep authenticated app routing disabled."
  }
}
locals {
  tags = { Project = var.name_prefix, Owner = var.owner, Issue = "25", ExpiresAt = var.expires_at, ManagedBy = "Terraform", Environment = "isolated-lab" }
  nodes = merge(
    { for i in range(3) : "cp-${i + 1}" => { role = "control", az = var.availability_zones[i], type = "t4g.medium", disk = 20 } },
    { for i in range(3) : "worker-${i + 1}" => { role = "worker", az = var.availability_zones[i], type = "t4g.large", disk = 40 } },
    { data = { role = "data", az = var.availability_zones[0], type = "t4g.large", disk = 20 } }
  )
}
variable "hosted_zone_id" {
  type     = string
  default  = null
  nullable = true
}

variable "retained_node_bootstrap" {
  description = "Original immutable user-data from an explicitly SHA-pinned recovery state. No ignore_changes is used."
  type        = map(string)
  default     = {}
  sensitive   = true
  validation {
    condition     = alltrue([for key, value in var.retained_node_bootstrap : contains(["cp-1", "cp-2", "cp-3", "worker-1", "worker-2", "worker-3", "data"], key) && length(value) > 0 && length(value) <= 21844 && can(regex("^[A-Za-z0-9+/=]+$", value))])
    error_message = "Only original compressed bootstrap payloads for the reviewed seven lab nodes are allowed."
  }
}
