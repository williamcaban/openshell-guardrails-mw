# Pinned by digest so every build starts from the same image. To update, look up the new digest:
#   skopeo inspect --raw docker://registry.access.redhat.com/ubi9/python-312:latest | sha256sum
FROM registry.access.redhat.com/ubi9/python-312:1-1796235315@sha256:fe8ca882d4a0168b1761ce4baaccd85c800eaffef63f9a130d0d4a74ea26424a
USER 0
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
RUN pip install --no-cache-dir uv==0.13.9
COPY --chmod=644 pyproject.toml uv.lock ./
# Runtime dependencies only, exactly as locked; fails if uv.lock is out of date.
RUN uv sync --locked --no-dev --python python3.12
COPY --chmod=755 guardrails_mw ./guardrails_mw
COPY --chmod=755 gen ./gen
USER 1001
EXPOSE 50051
CMD ["/app/.venv/bin/python", "-m", "guardrails_mw", "--bind", "0.0.0.0:50051"]
