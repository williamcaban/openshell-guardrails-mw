#!/usr/bin/env bash
# Generate Python gRPC stubs from the OpenShell protos, pinned to the commit
# this middleware was developed against. Override with OPENSHELL_REF.
set -euo pipefail
cd "$(dirname "$0")/.."
REF="${OPENSHELL_REF:-1baf3f502596059b3fb71a9af34bc9c014cf3f7c}"
SRC=.openshell-src
if [ ! -d "$SRC/.git" ]; then
  git clone --filter=blob:none --no-checkout https://github.com/NVIDIA/OpenShell.git "$SRC"
fi
git -C "$SRC" fetch --depth 1 origin "$REF"
git -C "$SRC" sparse-checkout set proto
git -C "$SRC" checkout --force FETCH_HEAD
mkdir -p gen
python3 -m grpc_tools.protoc -I "$SRC/proto" --python_out=gen --grpc_python_out=gen \
  supervisor_middleware.proto extension.proto
echo "stubs generated in gen/ from OpenShell $REF"
