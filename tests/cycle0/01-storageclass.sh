#!/usr/bin/env bash
# nfs is the only default StorageClass.
source "$(dirname "$0")/common.sh"
defaults=$(K get sc -o jsonpath='{range .items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")]}{.metadata.name}{"\n"}{end}')
echo "default classes: ${defaults:-<none>}"
[[ "$defaults" == "nfs" ]] && ok "nfs is the only default StorageClass" || bad "default classes are: ${defaults:-none}"
finish
