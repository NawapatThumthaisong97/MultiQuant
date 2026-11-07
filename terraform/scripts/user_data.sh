#!/usr/bin/env bash
# ==============================================================================
# MultiQuant EC2 Automated Bootstrap Script (Cloud-Init)
# Installs Docker, Docker Compose, AWS CLI, configures 2GB Swap and hardening
# ==============================================================================
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

echo "===> [1/6] Updating Ubuntu package repositories..."
apt-get update -y
apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    lsb-release \
    jq \
    unzip \
    htop \
    git

echo "===> [2/6] Configuring 2GB Swap to protect against Out-Of-Memory (OOM)..."
if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
    sysctl vm.swappiness=10
    echo 'vm.swappiness=10' >> /etc/sysctl.conf
fi

echo "===> [3/6] Installing official Docker CE & Docker Compose..."
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  tee /etc/apt/sources.list.d/docker.list > /dev/null

apt-get update -y
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# Enable Docker and add default 'ubuntu' user to docker group
systemctl enable --now docker
usermod -aG docker ubuntu

# Configure Docker Log Rotation to prevent disk overflow
cat <<EOF > /etc/docker/daemon.json
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
EOF
systemctl restart docker

echo "===> [4/6] Installing AWS CLI v2..."
curl -s "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "/tmp/awscliv2.zip"
unzip -q /tmp/awscliv2.zip -d /tmp
/tmp/aws/install --update
rm -rf /tmp/aws /tmp/awscliv2.zip

echo "===> [5/6] Verifying and enabling Amazon SSM Agent..."
snap install amazon-ssm-agent --classic || true
systemctl enable --now snap.amazon-ssm-agent.amazon-ssm-agent.service || true

echo "===> [6/6] Creating application directories..."
mkdir -p /opt/multiquant
chown -R ubuntu:ubuntu /opt/multiquant

echo "===> MultiQuant Cloud-Init Bootstrap Complete! Ready for trading deployment."

