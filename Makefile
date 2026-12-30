DEV_PYTHON ?= python3.12
CORE_PYTHON ?= .venv/bin/python
GCLOUD_BIN ?= gcloud
ANSIBLE_CONFIG_PATH ?= automation/ansible/ansible.cfg
ANSIBLE_INVENTORY ?= automation/ansible/inventories/dev.yml
ANSIBLE_EXAMPLE_INVENTORY ?= automation/ansible/inventories/dev.example.yml
ANSIBLE_CONTROL_INVENTORY ?= automation/ansible/inventories/dev.yml
ANSIBLE_TARGET_INVENTORY ?= automation/ansible/inventories/chaos-eval.yml
ANSIBLE_OBSERVABILITY_INVENTORY ?= automation/ansible/inventories/observability.yml
RCA_GROUND_TRUTH ?=
RCA_PREDICTION ?=
EVIDENCE_GATE_POLICY ?= oom-signature-union-restart-v3
EVALUATION_MATRIX_MANIFEST ?=
EVALUATION_MATRIX_RESUME ?=
HOLDOUT_EVALUATION_MATRIX_RESUME ?=
STRUCTURED_OUTPUT_EVALUATION_RESUME ?=
CHECKOUT_OOM_SCENARIO_PATH ?= evaluation/scenarios/checkoutservice-oom.yaml
PAYMENT_IMAGE_PULL_SCENARIO_PATH ?= evaluation/scenarios/paymentservice-image-pull.yaml
CHECKOUT_MISSING_CONFIGMAP_SCENARIO_PATH ?= evaluation/scenarios/checkoutservice-missing-configmap.yaml
NO_FAULT_CONTROL_SCENARIO_PATH ?= evaluation/scenarios/frontend-no-fault-normal.yaml
NATIVE_ALERT_NAME ?= OnlineBoutiqueCheckoutHighFailureRate

.PHONY: bootstrap-dev validate-docs validate-phase0 test-core validate-core test-sli-duplicate-analysis test-network-policy-rca validate-alert-rules deploy-workload-alerts smoke-agent-rca \
	smoke-live-krca smoke-live-stategraph \
	sync-knowledge-vectors sync-incident-memory-vectors test-incident-memory test-recovery test-recovery-prometheus evaluate-knowledge-retrieval evaluate-rca gcp-readiness \
	render-online-boutique build-online-boutique-otel-images terraform-fmt terraform-validate \
	render-incident-platform build-incident-platform-image \
	bootstrap-ansible ansible-syntax ansible-ping bootstrap-kubernetes \
	verify-kubernetes render-observability deploy-observability \
	verify-observability deploy-online-boutique verify-online-boutique \
	render-chaos-mesh deploy-chaos-mesh verify-chaos-mesh \
	render-viewer-frontend build-viewer-frontend-image \
	deploy-incident-platform deploy-incident-worker deploy-network-observability deploy-hubble-ui verify-incident-platform \
	deploy-viewer-api deploy-viewer-frontend verify-viewer-frontend evaluate-checkout-oom verify-prometheus-rca \
	evaluate-payment-image-pull \
	evaluate-checkout-missing-configmap \
	evaluate-no-fault-control \
	deploy-three-domain smoke-krca-coverage summarize-checkout-oom \
	verify-evaluation-runtime plan-evaluation-matrix evaluate-matrix \
	verify-structured-output-boundary plan-structured-output-evaluation \
	evaluate-structured-output-evaluation score-structured-output-evaluation \
	plan-holdout-matrix evaluate-holdout-matrix summarize-evaluation-matrix plan-native-cross-service verify-native-cross-service

bootstrap-dev:
	$(DEV_PYTHON) -m venv .venv
	.venv/bin/python -m pip install --requirement requirements-dev.txt

validate-docs:
	$(DEV_PYTHON) tools/check_markdown_links.py

validate-phase0:
	.venv/bin/python tools/validate_phase0.py

test-core:
	PYTHONPATH=src $(CORE_PYTHON) -m unittest discover -s tests -v

test-sli-duplicate-analysis:
	PYTHONPATH=src $(CORE_PYTHON) -m unittest discover -s tests -p 'test_sli_duplicate_analysis.py' -v

validate-core: validate-phase0 test-core

test-network-policy-rca:
	PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_network_policy_rca.py' -v

validate-alert-rules:
	.venv/bin/python tools/test_alert_rules.py

deploy-workload-alerts:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/deploy-workload-alerts.yml

smoke-agent-rca:
	PYTHONPATH=src:. .venv/bin/python tools/smoke_agent_rca.py

smoke-live-krca:
	PYTHONPATH=src .venv/bin/python tools/smoke_live_krca.py

smoke-live-stategraph:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/smoke-live-stategraph.yml

sync-knowledge-vectors:
	PYTHONPATH=src .venv/bin/python tools/sync_knowledge_vectors.py

# Both syncs use the local Ollama model unless KNOWLEDGE_EMBEDDING_PROVIDER=openai.
sync-incident-memory-vectors:
	PYTHONPATH=src .venv/bin/python tools/sync_knowledge_vectors.py --source incident-memory

# Set PGVECTOR_TEST_DSN to a disposable database that has the vector extension.
test-incident-memory:
	PYTHONPATH=src $(CORE_PYTHON) -m unittest tests.test_incident_memory tests.test_embeddings tests.test_vector_knowledge tests.test_knowledge_retrieval -v

# Set POSTGRES_TEST_DSN to a disposable database to include its integration tests.
test-recovery:
	PYTHONPATH=src $(CORE_PYTHON) -m unittest tests.test_recovery -v

test-recovery-prometheus:
	RECOVERY_PROMETHEUS_TEST=1 PYTHONPATH=src $(CORE_PYTHON) -m unittest tests.test_recovery_prometheus -v

evaluate-knowledge-retrieval:
	PYTHONPATH=src .venv/bin/python tools/evaluate_knowledge_retrieval.py

evaluate-rca:
	PYTHONPATH=src .venv/bin/python tools/evaluate_rca.py \
		--ground-truth "$(RCA_GROUND_TRUTH)" \
		--prediction "$(RCA_PREDICTION)"

gcp-readiness:
	.venv/bin/python tools/check_gcp_readiness.py

render-online-boutique:
	kubectl kustomize platform/online-boutique

render-incident-platform:
	kubectl kustomize platform/incident-platform

render-viewer-frontend:
	kubectl kustomize platform/incident-viewer-frontend

build-online-boutique-otel-images:
	GCLOUD_BIN=$(GCLOUD_BIN) tools/build_online_boutique_otel_images.sh

build-incident-platform-image:
	GCLOUD_BIN=$(GCLOUD_BIN) tools/build_incident_platform_image.sh

build-viewer-frontend-image:
	GCLOUD_BIN=$(GCLOUD_BIN) tools/build_viewer_frontend_image.sh

render-observability:
	helm template local-path-provisioner \
		oci://ghcr.io/rancher/local-path-provisioner/charts/local-path-provisioner \
		--version 0.0.36 --namespace local-path-storage \
		--values platform/observability/local-path-values.yaml >/dev/null
	helm template monitoring \
		oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack \
		--version 88.5.3 --namespace observability \
		--values platform/observability/kube-prometheus-stack-values.yaml >/dev/null
	helm template loki \
		oci://ghcr.io/grafana-community/helm-charts/loki \
		--version 18.11.0 --namespace observability \
		--values platform/observability/loki-values.yaml >/dev/null
	helm repo add grafana https://grafana.github.io/helm-charts --force-update >/dev/null
	helm repo update grafana >/dev/null
	kubectl kustomize platform/observability/tempo >/dev/null
	kubectl kustomize platform/observability/tempo-receiver >/dev/null
	helm template alloy grafana/alloy \
		--version 1.11.1 --namespace observability \
		--values platform/observability/alloy-values.yaml >/dev/null

render-chaos-mesh:
	helm repo add chaos-mesh https://charts.chaos-mesh.org --force-update >/dev/null
	helm repo update chaos-mesh >/dev/null
	helm template chaos-mesh chaos-mesh/chaos-mesh \
		--version 2.8.4 --namespace chaos-mesh \
		--values platform/chaos-mesh/values.yaml >/dev/null

terraform-fmt:
	terraform fmt -check -recursive infra/terraform

terraform-validate:
	terraform -chdir=infra/terraform/environments/dev init -backend=false -input=false
	terraform -chdir=infra/terraform/environments/dev validate

bootstrap-ansible:
	$(DEV_PYTHON) -m venv .venv-ansible
	.venv-ansible/bin/python -m pip install --requirement automation/ansible/requirements.txt

ansible-syntax:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/chaos-eval.example.yml --syntax-check \
		automation/ansible/playbooks/deploy-hubble-ui.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-incident-worker.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml --syntax-check \
		automation/ansible/playbooks/deploy-network-observability.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/deploy-workload-alerts.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/bootstrap.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/verify.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-observability.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/verify-observability.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/chaos-eval.example.yml --syntax-check \
		automation/ansible/playbooks/deploy-chaos-mesh.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/chaos-eval.example.yml --syntax-check \
		automation/ansible/playbooks/verify-chaos-mesh.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-online-boutique.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/verify-online-boutique.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/smoke-live-stategraph.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-incident-platform.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/verify-incident-platform.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-incident-viewer-frontend.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/deploy-incident-viewer-api.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_EXAMPLE_INVENTORY) --syntax-check \
		automation/ansible/playbooks/verify-incident-viewer-frontend.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/evaluate-checkout-oom.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/verify-prometheus-rca.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/verify-native-cross-service.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/evaluate-payment-image-pull.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/evaluate-checkout-missing-configmap.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/evaluate-no-fault-control.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml --syntax-check \
		automation/ansible/playbooks/verify-evaluation-runtime.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/deploy-three-domain.yml
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i automation/ansible/inventories/dev.example.yml \
		-i automation/ansible/inventories/chaos-eval.example.yml \
		-i automation/ansible/inventories/observability.example.yml \
		--syntax-check automation/ansible/playbooks/smoke-krca-coverage.yml

ansible-ping:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible \
		-i $(ANSIBLE_INVENTORY) kubernetes_nodes -m ansible.builtin.ping

bootstrap-kubernetes:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) automation/ansible/playbooks/bootstrap.yml

verify-kubernetes:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) automation/ansible/playbooks/verify.yml

deploy-observability:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/deploy-observability.yml

verify-observability:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/verify-observability.yml

deploy-chaos-mesh:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		automation/ansible/playbooks/deploy-chaos-mesh.yml

verify-chaos-mesh:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		automation/ansible/playbooks/verify-chaos-mesh.yml

deploy-online-boutique:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/deploy-online-boutique.yml

verify-online-boutique:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/verify-online-boutique.yml

deploy-incident-platform:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/deploy-incident-platform.yml

verify-incident-platform:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_INVENTORY) \
		automation/ansible/playbooks/verify-incident-platform.yml

deploy-viewer-api:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		automation/ansible/playbooks/deploy-incident-viewer-api.yml

deploy-incident-worker:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		automation/ansible/playbooks/deploy-incident-worker.yml

deploy-network-observability:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_TARGET_INVENTORY) -i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/deploy-network-observability.yml

deploy-hubble-ui:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		automation/ansible/playbooks/deploy-hubble-ui.yml

deploy-viewer-frontend:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		automation/ansible/playbooks/deploy-incident-viewer-frontend.yml

verify-viewer-frontend:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		automation/ansible/playbooks/verify-incident-viewer-frontend.yml

deploy-three-domain:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/deploy-three-domain.yml

smoke-krca-coverage:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/smoke-krca-coverage.yml

verify-prometheus-rca:
	@test "$(CONFIRM_CONTROLLED_FAULT)" = "yes" || \
		(echo "Refusing native alert fault: set CONFIRM_CONTROLLED_FAULT=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/verify-prometheus-rca.yml \
		--extra-vars native_alert_name=$(NATIVE_ALERT_NAME) \
		--extra-vars confirm_controlled_fault=yes \
		--extra-vars controlled_fault_environment=development

evaluate-checkout-oom:
	@test "$(CONFIRM_CONTROLLED_FAULT)" = "yes" || \
		(echo "Refusing controlled fault: set CONFIRM_CONTROLLED_FAULT=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/evaluate-checkout-oom.yml \
		--extra-vars confirm_controlled_fault=yes \
		--extra-vars controlled_fault_environment=development \
		--extra-vars checkout_oom_scenario_path="$(CHECKOUT_OOM_SCENARIO_PATH)"

evaluate-payment-image-pull:
	@test "$(CONFIRM_CONTROLLED_FAULT)" = "yes" || \
		(echo "Refusing controlled fault: set CONFIRM_CONTROLLED_FAULT=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/evaluate-payment-image-pull.yml \
		--extra-vars confirm_controlled_fault=yes \
		--extra-vars controlled_fault_environment=development \
		--extra-vars payment_image_pull_scenario_path="$(PAYMENT_IMAGE_PULL_SCENARIO_PATH)"

evaluate-checkout-missing-configmap:
	@test "$(CONFIRM_CONTROLLED_FAULT)" = "yes" || \
		(echo "Refusing controlled fault: set CONFIRM_CONTROLLED_FAULT=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/evaluate-checkout-missing-configmap.yml \
		--extra-vars confirm_controlled_fault=yes \
		--extra-vars controlled_fault_environment=development \
		--extra-vars checkout_missing_configmap_scenario_path="$(CHECKOUT_MISSING_CONFIGMAP_SCENARIO_PATH)"

evaluate-no-fault-control:
	@test "$(CONFIRM_NO_FAULT_CONTROL)" = "yes" || \
		(echo "Refusing no-fault evaluation: set CONFIRM_NO_FAULT_CONTROL=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/evaluate-no-fault-control.yml \
		--extra-vars confirm_no_fault_control=yes \
		--extra-vars controlled_fault_environment=development \
		--extra-vars no_fault_control_scenario_path="$(NO_FAULT_CONTROL_SCENARIO_PATH)"

summarize-checkout-oom:
	PYTHONPATH=src .venv/bin/python tools/summarize_controlled_fault_observations.py \
		--scenario-id scenario-checkoutservice-oom-chaos-mesh-change-stress \
		--evidence-gate-policy $(EVIDENCE_GATE_POLICY) \
		--minimum-runs 5

verify-evaluation-runtime:
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		automation/ansible/playbooks/verify-evaluation-runtime.yml

verify-native-cross-service:
	@test "$(CONFIRM_CONTROLLED_FAULT)" = "yes" || \
		(echo "Refusing native cross-service fault: set CONFIRM_CONTROLLED_FAULT=yes" >&2; exit 2)
	ANSIBLE_CONFIG=$(ANSIBLE_CONFIG_PATH) .venv-ansible/bin/ansible-playbook \
		-i $(ANSIBLE_CONTROL_INVENTORY) \
		-i $(ANSIBLE_TARGET_INVENTORY) \
		-i $(ANSIBLE_OBSERVABILITY_INVENTORY) \
		automation/ansible/playbooks/verify-native-cross-service.yml \
		--extra-vars confirm_controlled_fault=yes \
		--extra-vars controlled_fault_environment=development

plan-native-cross-service:
	@PYTHONPATH=src:. .venv/bin/python tools/plan_native_cross_service.py

plan-evaluation-matrix:
	@PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py

evaluate-matrix:
	PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py --execute $(if $(strip $(EVALUATION_MATRIX_RESUME)),--resume "$(EVALUATION_MATRIX_RESUME)",)

verify-structured-output-boundary:
	@PYTHONPATH=src:. .venv/bin/python tools/verify_structured_output_evaluation.py

plan-structured-output-evaluation: verify-structured-output-boundary
	@PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py --matrix structured-output-v2

evaluate-structured-output-evaluation: verify-structured-output-boundary
	PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py --matrix structured-output-v2 --execute $(if $(strip $(STRUCTURED_OUTPUT_EVALUATION_RESUME)),--resume "$(STRUCTURED_OUTPUT_EVALUATION_RESUME)",)

score-structured-output-evaluation:
	@test -n "$(EVALUATION_MATRIX_MANIFEST)" || \
		(echo "Set EVALUATION_MATRIX_MANIFEST to a private matrix manifest" >&2; exit 2)
	PYTHONPATH=src:. .venv/bin/python tools/verify_structured_output_evaluation.py \
		--manifest "$(EVALUATION_MATRIX_MANIFEST)"

plan-holdout-matrix:
	@PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py --matrix holdout-v1

evaluate-holdout-matrix:
	PYTHONPATH=src:. .venv/bin/python tools/run_evaluation_matrix.py --matrix holdout-v1 --execute $(if $(strip $(HOLDOUT_EVALUATION_MATRIX_RESUME)),--resume "$(HOLDOUT_EVALUATION_MATRIX_RESUME)",)

summarize-evaluation-matrix:
	@test -n "$(EVALUATION_MATRIX_MANIFEST)" || \
		(echo "Set EVALUATION_MATRIX_MANIFEST to a private matrix manifest" >&2; exit 2)
	PYTHONPATH=src:. .venv/bin/python tools/summarize_evaluation_matrix.py \
		--manifest "$(EVALUATION_MATRIX_MANIFEST)"
