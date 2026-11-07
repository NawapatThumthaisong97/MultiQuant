variable "aws_region" {
  type        = string
  description = "AWS Region to deploy MultiQuant. Default: ap-northeast-1 (Tokyo - Co-located with Binance Matching Engine for 1-3ms latency)."
  default     = "ap-northeast-1"
}

variable "project_name" {
  type        = string
  description = "Name identifier prefix for all created AWS resources."
  default     = "multiquant"
}

variable "environment" {
  type        = string
  description = "Deployment environment (prod, staging, dev)."
  default     = "prod"
}

variable "instance_type" {
  type        = string
  description = "EC2 instance size. 't3.micro' (1GB RAM - Free Tier eligible) or 't3.small' (2GB RAM - Recommended for Docker + Grafana + Prometheus)."
  default     = "t3.small"
}

variable "root_volume_size" {
  type        = number
  description = "EBS Root Volume size in GB (gp3 SSD with encryption)."
  default     = 20
}

variable "enable_ssh" {
  type        = bool
  description = "Whether to open Port 22 in Security Group. Default FALSE because AWS SSM Session Manager allows 100% secure zero-port shell access."
  default     = false
}

variable "allowed_ssh_cidr" {
  type        = string
  description = "Your personal Public IP CIDR (e.g. '123.45.67.89/32') if enable_ssh is set to true. NEVER leave as 0.0.0.0/0."
  default     = ""
}

variable "enable_s3_backup" {
  type        = bool
  description = "Whether to provision an encrypted S3 bucket for automated SQLite state backups."
  default     = true
}

