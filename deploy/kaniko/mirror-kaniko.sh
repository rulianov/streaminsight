#!/usr/bin/env bash
# Mirror the pinned Kaniko image into ECR (streaminsight/kaniko). Needs `crane` (or skopeo) and
# an ECR login from the existing aws profile. Run by the deployer once; prints the pinned reference.
set -euo pipefail
cd "$(dirname "$0")"; source ./kaniko.env
ACCOUNT_ID="${ACCOUNT_ID:-$(aws sts get-caller-identity --query Account --output text)}"
REG="${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com"
aws ecr describe-repositories --repository-names streaminsight/kaniko --region us-east-1 >/dev/null 2>&1 || \
  aws ecr create-repository --repository-name streaminsight/kaniko --image-tag-mutability IMMUTABLE --region us-east-1 >/dev/null
aws ecr get-login-password --region us-east-1 | crane auth login "$REG" -u AWS --password-stdin
crane copy "${KANIKO_UPSTREAM}@${KANIKO_DIGEST}" "${REG}/streaminsight/kaniko:${KANIKO_VERSION}"
echo "KANIKO_IMAGE=${REG}/streaminsight/kaniko@${KANIKO_DIGEST}"
