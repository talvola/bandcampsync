#!/bin/bash
# One-time setup of the sweep instance (Amazon Linux 2023), run as root through SSM:
#   aws ssm send-command --document-name AWS-RunShellScript ... (see deploy/aws/README.md)
# Idempotent: re-running it upgrades uv and re-syncs the venv.
set -e
dnf install -y -q git unzip
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
mkdir -p /opt/bandcampfree
cd /opt/bandcampfree
[ -d repo ] || git clone -q https://github.com/talvola/bandcampsync.git repo
cd repo
export UV_PYTHON_INSTALL_DIR=/opt/bandcampfree/python
uv sync -q --extra gmail
uv run python -c 'import bandcampsync.freesync, sys; print(sys.version)'
