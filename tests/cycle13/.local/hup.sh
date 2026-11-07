#!/usr/bin/env bash
# hup.sh [--set ...]: helm upgrade with extra sets on top of the saved rev-7 values; no args = restore
cd /Users/rulianov/AppDevelopment/Claude/streaminsight/.claude/worktrees/main-merge
helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-values -f tests/cycle13/.local/helm-values-rev7.yaml "$@" --wait --timeout 5m | head -3
