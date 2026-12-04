"""Import shim for the generated protobuf stubs (run scripts/gen_stubs.sh first).

The generated *_grpc.py modules import their siblings by top-level name, so gen/ goes on
sys.path. It is appended, so nothing in gen/ can shadow the standard library or a dependency.
"""
import os
import sys

_GEN = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "gen"))
if _GEN not in sys.path:
    sys.path.append(_GEN)

import extension_pb2 as ext  # noqa: E402
import supervisor_middleware_pb2 as pb  # noqa: E402
import supervisor_middleware_pb2_grpc as pb_grpc  # noqa: E402

__all__ = ["ext", "pb", "pb_grpc"]
