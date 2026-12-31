# The official Cilium image includes the matching Hubble CLI. Copy only that
# binary; keep the dataplane, Relay and their privileges outside this runtime.
FROM quay.io/cilium/cilium:v1.20.1@sha256:ae9ea21f7427fe24bc6ea7247eb552157a1b0a431744045d3f641545ca71d11b AS hubble-cli

FROM docker.io/library/python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /run/agent-rca/git/checkout

COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir --requirement /app/requirements.txt

COPY src /app/src
COPY contracts /app/contracts
COPY db /app/db
COPY knowledge /app/knowledge
COPY config/online-boutique-krca.yaml /app/config/online-boutique-krca.yaml
COPY config/network-dependency-paths.json /app/config/network-dependency-paths.json
COPY tools/run_stategraph_reconciler.py /app/tools/run_stategraph_reconciler.py
COPY tools/run_incident_receiver.py /app/tools/run_incident_receiver.py
COPY tools/run_incident_worker.py /app/tools/run_incident_worker.py
COPY tools/run_agent_worker.py /app/tools/run_agent_worker.py
COPY tools/run_investigation_worker.py /app/tools/run_investigation_worker.py
COPY tools/run_incident_viewer.py /app/tools/run_incident_viewer.py
COPY tools/run_discovery.py /app/tools/run_discovery.py
COPY tools/import_discovery.py /app/tools/import_discovery.py
COPY tools/manage_incident_memory.py /app/tools/manage_incident_memory.py
COPY tools/manage_recovery_actions.py /app/tools/manage_recovery_actions.py
COPY tools/manage_feedback.py /app/tools/manage_feedback.py
COPY tools/check_change_risk.py /app/tools/check_change_risk.py
COPY tools/sync_knowledge_vectors.py /app/tools/sync_knowledge_vectors.py
COPY tools/manage_deployment_changes.py /app/tools/manage_deployment_changes.py
COPY tools/incident_groups.py /app/tools/incident_groups.py
COPY tools/recommend_recovery.py /app/tools/recommend_recovery.py
COPY tools/manage_retention.py /app/tools/manage_retention.py
COPY tools/check_slo_impact.py /app/tools/check_slo_impact.py
COPY tools/replay_incidents.py /app/tools/replay_incidents.py
COPY tools/evaluate_investigation_history.py /app/tools/evaluate_investigation_history.py

COPY --from=hubble-cli /usr/bin/hubble /usr/local/bin/hubble
RUN hubble version | grep -F 'hubble v1.20.1@'

RUN chown -R 65532:65532 /app

USER 65532:65532

ENTRYPOINT ["python", "/app/tools/run_stategraph_reconciler.py"]
