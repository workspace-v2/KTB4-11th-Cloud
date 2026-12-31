terraform {
  required_version = "~> 1.16.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.65.0"
    }
  }
}
provider "aws" {
  region              = "ap-northeast-2"
  allowed_account_ids = [var.expected_account_id]
  default_tags { tags = local.tags }
}
data "aws_availability_zones" "available" { state = "available" }
data "aws_ami" "node" {
  owners = ["099720109477"]
  filter {
    name   = "image-id"
    values = [var.ami_id]
  }
  filter {
    name   = "architecture"
    values = ["arm64"]
  }
  filter {
    name   = "state"
    values = ["available"]
  }
}
