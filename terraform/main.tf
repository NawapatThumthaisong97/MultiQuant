# -----------------------------------------------------------------------------
# MultiQuant Production AWS Infrastructure
# Provisions: VPC, Subnet, Route Table, Zero-Inbound Security Group,
#             Elastic IP (Static Binance Whitelist), and Hardened EC2 Bot Instance.
# -----------------------------------------------------------------------------

# 1. Fetch Latest Official Ubuntu 24.04 LTS (Noble) AMI from Canonical
data "aws_ami" "ubuntu_24_04" {
  most_recent = true
  owners      = ["099720109477"] # Canonical official owner ID

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# 2. Virtual Private Cloud (VPC)
resource "aws_vpc" "main" {
  #checkov:skip=CKV2_AWS_11:Flow logs cost extra (CloudWatch or S3); left out for a single-instance bot
  cidr_block           = "10.0.0.0/16"
  enable_dns_hostnames = true
  enable_dns_support   = true

  tags = {
    Name = "${var.project_name}-vpc-${var.environment}"
  }
}

# 2b. Lock down the VPC's default security group (no rules = no traffic)
resource "aws_default_security_group" "default" {
  vpc_id = aws_vpc.main.id

  tags = {
    Name = "${var.project_name}-default-sg-locked-${var.environment}"
  }
}

# 3. Internet Gateway (IGW)
resource "aws_internet_gateway" "igw" {
  vpc_id = aws_vpc.main.id

  tags = {
    Name = "${var.project_name}-igw-${var.environment}"
  }
}

# 4. Public Subnet (Tokyo ap-northeast-1a)
resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.main.id
  cidr_block              = "10.0.1.0/24"
  availability_zone       = "${var.aws_region}a"
  map_public_ip_on_launch = false # We use explicit Elastic IP instead

  tags = {
    Name = "${var.project_name}-public-subnet-${var.environment}"
  }
}

# 5. Route Table & IGW Association
resource "aws_route_table" "public_rt" {
  vpc_id = aws_vpc.main.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.igw.id
  }

  tags = {
    Name = "${var.project_name}-public-rt-${var.environment}"
  }
}

resource "aws_route_table_association" "public_assoc" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public_rt.id
}

# 6. Hardened Security Group (Zero Inbound Attack Surface by default)
resource "aws_security_group" "bot_sg" {
  name        = "${var.project_name}-sg-${var.environment}"
  description = "Security group for MultiQuant bot. Zero inbound ports by default; relies on AWS SSM."
  vpc_id      = aws_vpc.main.id

  # Optional SSH ingress if explicitly enabled by user
  dynamic "ingress" {
    for_each = var.enable_ssh && var.allowed_ssh_cidr != "" ? [1] : []
    content {
      description = "SSH access restricted to authorized IP"
      from_port   = 22
      to_port     = 22
      protocol    = "tcp"
      cidr_blocks = [var.allowed_ssh_cidr]
    }
  }

  # Outbound egress limited to what the bot uses. DNS and NTP go to the Amazon
  # resolver and time service, which security groups do not filter.
  egress {
    description = "HTTPS: Binance REST/WebSocket, Discord, AWS APIs, Docker and PyPI"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "Binance spot WebSocket stream (stream.binance.com:9443)"
    from_port   = 9443
    to_port     = 9443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "HTTP: Ubuntu apt mirrors"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${var.project_name}-sg-${var.environment}"
  }
}

# 7. Elastic IP (Static Public IPv4 for Binance API IP Whitelisting)
resource "aws_eip" "bot_eip" {
  domain = "vpc"

  tags = {
    Name = "${var.project_name}-static-eip-${var.environment}"
  }

  depends_on = [aws_internet_gateway.igw]
}

# 8. EC2 Trading Bot Instance
resource "aws_instance" "trading_bot" {
  #checkov:skip=CKV_AWS_126:Detailed monitoring is billed per instance; basic 5-minute metrics are enough here
  ami                  = data.aws_ami.ubuntu_24_04.id
  instance_type        = var.instance_type
  subnet_id            = aws_subnet.public.id
  iam_instance_profile = aws_iam_instance_profile.bot_profile.name

  vpc_security_group_ids = [aws_security_group.bot_sg.id]
  ebs_optimized          = true

  # Cloud-Init Bootstrap Script
  user_data = file("${path.module}/scripts/user_data.sh")

  # Hardened EBS Root Volume
  root_block_device {
    volume_size           = var.root_volume_size
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true

    tags = {
      Name = "${var.project_name}-root-volume-${var.environment}"
    }
  }

  # Security Hardening: Enforce IMDSv2 (Blocks SSRF credential theft)
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 strictly enforced
    http_put_response_hop_limit = 1
  }

  tags = {
    Name = "${var.project_name}-bot-${var.environment}"
  }
}

# 9. Associate Static Elastic IP with EC2 Instance
resource "aws_eip_association" "eip_assoc" {
  instance_id   = aws_instance.trading_bot.id
  allocation_id = aws_eip.bot_eip.id
}

