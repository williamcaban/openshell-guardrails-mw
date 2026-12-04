# Test-only NeMo Guardrails server with an SSN-masking input rail (tests/nemo_mask_config).
FROM registry.access.redhat.com/ubi9/python-312:latest
USER 0
RUN pip install --no-cache-dir "nemoguardrails[server]==0.25.0"
COPY --chmod=755 nemo_mask_config /cfg/mask
USER 1001
ENV OPENAI_API_KEY=dummy
EXPOSE 8000
CMD ["nemoguardrails", "server", "--config", "/cfg", "--default-config-id", "mask", "--port", "8000"]
