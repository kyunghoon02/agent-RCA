"""Select scoped discovery edges for ordinary Prometheus-backed KRCA collection."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Mapping

from .discovery import DiscoveryRepository, DiscoveryScope
from .evidence import parse_time
from .krca import APIRef
from .krca_runtime import KRCARuntimeConfig, KRCARuntimeProfile
from .providers.krca_metrics import APIDependencySpec, PrometheusAPIFeatureProvider


class KRCADiscovery:
    def __init__(
        self, repository: DiscoveryRepository, scope: DiscoveryScope,
        config: KRCARuntimeConfig, *, max_depth: int, max_services: int,
    ):
        self._repository = repository
        self._scope = scope
        self._config = config
        self._max_depth = max_depth
        self._max_services = max_services

    def profile(
        self, incident: Mapping[str, Any], profile: KRCARuntimeProfile,
        *, cutoff: datetime | None = None,
    ) -> KRCARuntimeProfile:
        labels = incident["alert"]["labels"]
        if (
            labels.get("cluster_id", self._scope.cluster_id) != self._scope.cluster_id
            or labels.get("environment", self._scope.environment) != self._scope.environment
            or incident["source_entity"]["namespace"] != self._scope.namespace
        ):
            return profile
        window = incident["window"]
        baseline = parse_time(window["baseline_start"], "baseline_start")
        if cutoff is not None:
            incident_start = parse_time(window["incident_start"], "incident_start")
            cutoff = min(cutoff, incident_start + timedelta(seconds=self._config.collection.window_seconds))
            for field in ("incident_end", "recovery_end"):
                if window[field] is not None:
                    cutoff = min(cutoff, parse_time(window[field], field))
        selected = self._repository.incident_selection(
            incident["incident_id"], self._scope, profile.profile_id,
            baseline, cutoff,
            lambda edges: self._select(profile, edges),
        )
        extra = tuple(
            APIDependencySpec(edge_id, APIRef(*parent), APIRef(*child))
            for edge_id, parent, child in selected
        )
        resources = dict.fromkeys(profile.resource_names)
        for edge in extra:
            resources.setdefault(edge.parent.service)
            resources.setdefault(edge.child.service)
        return replace(
            profile, dependencies=(*profile.dependencies, *extra),
            resource_names=tuple(resources),
        )

    def _select(self, profile: KRCARuntimeProfile, edges: list[dict]) -> list:
        explicit = list(profile.dependencies)
        identities = {(edge.parent, edge.child) for edge in explicit}
        edge_ids = {edge.edge_id for edge in explicit}
        budget = min(self._config.collection.max_edges, self._config.collection.max_evidence_items)
        outgoing = {}
        for edge in edges:
            if edge["state"] not in {"FIRST_SEEN", "ACTIVE"}:
                continue
            parent = APIRef(edge["source_service"], edge["source_operation"])
            child = APIRef(edge["target_service"], edge["target_operation"])
            # Discovered names may reach namespace-scoped Kubernetes lookups.
            if parent != child and re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", child.service
            ):
                outgoing.setdefault(parent, []).append((child, edge["trace_count"]))
        for options in outgoing.values():
            options.sort(key=lambda option: (-option[1], option[0]))

        # Traverse curated edges first, then extend from reachable nodes within the
        # same provider/depth limits. An observed path is a candidate for metrics.
        manual = {}
        for edge in explicit:
            manual.setdefault(edge.parent, []).append(edge.child)
        frontier = [profile.alerting_api]
        reached = set(frontier)
        services = {profile.alerting_api.service}
        services.update(api.service for pair in identities for api in pair)
        selected = []
        for _ in range(self._max_depth):
            following = []
            for parent in frontier:
                options = [(child, True) for child in manual.get(parent, ())]
                options.extend((child, False) for child, _ in outgoing.get(parent, ()))
                for child, curated in options:
                    if not curated and (parent, child) not in identities:
                        if len(explicit) >= budget:
                            continue
                        if child.service not in services and len(services) >= self._max_services:
                            continue
                        parent_key = (parent.service, parent.operation)
                        child_key = (child.service, child.operation)
                        digest = hashlib.sha256(json.dumps((parent_key, child_key)).encode()).hexdigest()
                        edge_id = "discovery-" + digest[:40]
                        candidate = APIDependencySpec(edge_id, parent, child)
                        if edge_id in edge_ids or (
                            PrometheusAPIFeatureProvider._predicted_query_count((*explicit, candidate))
                            > self._config.collection.max_queries
                        ):
                            continue
                        explicit.append(candidate)
                        edge_ids.add(edge_id)
                        identities.add((parent, child))
                        services.add(child.service)
                        selected.append([edge_id, parent_key, child_key])
                    if child not in reached:
                        reached.add(child)
                        following.append(child)
            frontier = following
            if not frontier:
                break
        return selected
