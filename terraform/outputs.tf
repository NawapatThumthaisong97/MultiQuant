# -----------------------------------------------------------------------------
# Terraform Outputs for MultiQuant Deployment
# Displays essential endpoints, IP whitelists, and connection commands.
# -----------------------------------------------------------------------------

output "binance_whitelist_elastic_ip" {
  description = "Fixed Static Public IPv4 Address. COPY AND PASTE THIS INTO YOUR BINANCE API IP WHITELIST."
  value       = aws_eip.bot_eip.public_ip
}

output "instance_id" {
  description = "EC2 Instance ID for Systems Manager and operations."
  value       = aws_instance.trading_bot.id
}

output "aws_region" {
  description = "Deployed AWS Region (Tokyo - Co-located with Binance)."
  value       = var.aws_region
}

output "s3_backup_bucket" {
  description = "S3 bucket designated for SQLite state database backups."
  value       = var.enable_s3_backup ? aws_s3_bucket.backup_bucket[0].bucket : "Disabled"
}

output "connect_ssm_command" {
  description = "Copy-paste command to open an encrypted terminal shell without opening any SSH port."
  value       = "aws ssm start-session --target ${aws_instance.trading_bot.id} --region ${var.aws_region}"
}

output "view_grafana_port_forward_command" {
  description = "Run this in your local PowerShell to view Grafana securely at http://localhost:3000 via SSM tunnel (Zero open web ports)."
  value       = "aws ssm start-session --target ${aws_instance.trading_bot.id} --region ${var.aws_region} --document-name AWS-StartPortForwardingSession --parameters '{\"portNumber\":[\"3000\"],\"localPortNumber\":[\"3000\"]}'"
}

