"""Normalize local service declarations without resolving external references."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml


class DeclarationError(ValueError):
    """A sanitized input error safe to print from the importer."""


HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MAX_BYTES = 8 * 1024 * 1024
MAX_OPERATIONS = 1000


class LocalLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise DeclarationError("YAML aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise DeclarationError("Mapping keys must be unique strings")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise DeclarationError("Mapping keys must be unique strings")
    return result


def load_local(path: Path, source: str) -> list:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise DeclarationError("Input exceeds the file size limit")
        content = raw.decode("utf-8-sig")
        if source in {"routes", "protobuf"} or path.suffix.lower() == ".json":
            documents = [json.loads(content, object_pairs_hook=_json_object)]
        else:
            documents = list(yaml.load_all(content, Loader=LocalLoader))
    except (OSError, UnicodeError, yaml.YAMLError, json.JSONDecodeError, RecursionError):
        raise DeclarationError("Unable to parse local input") from None
    pending = list(documents)
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, field in value.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                    not isinstance(field, str) or not field.startswith("#")
                ):
                    raise DeclarationError("External references are unsupported")
                pending.append(field)
        elif isinstance(value, list):
            pending.extend(value)
    return documents


def identifier(value, limit=100):
    if not isinstance(value, str) or len(value) > limit or not IDENTIFIER.fullmatch(value):
        raise DeclarationError("Invalid declaration identifier")
    return value


def mapping(value):
    if not isinstance(value, dict):
        raise DeclarationError("Expected a mapping")
    return value


def sequence(value):
    if not isinstance(value, list):
        raise DeclarationError("Expected a list")
    return value


def http_operation(method, path):
    if not isinstance(method, str) or method.upper() not in HTTP_METHODS:
        raise DeclarationError("Invalid HTTP method")
    if not isinstance(path, str) or path.startswith("//"):
        raise DeclarationError("Invalid HTTP route template")
    path = re.sub(r"<(?:[A-Za-z_][A-Za-z0-9_]*:)?([A-Za-z_][A-Za-z0-9_]*)>", r"{\1}", path)
    path = re.sub(r"(?<=/):([A-Za-z_][A-Za-z0-9_]*)(?=/|$)", r"{\1}", path)
    if not re.fullmatch(r"/(?:[A-Za-z0-9._~/-]|\{[A-Za-z_][A-Za-z0-9_.-]*\})*", path):
        raise DeclarationError("Invalid HTTP route template")
    return operation(f"{method.upper()} {path}")


def operation(value):
    if not 1 <= len(value) <= 160:
        raise DeclarationError("Operation length exceeds the contract")
    return value


@dataclass(frozen=True)
class Declaration:
    service: str
    operations: tuple[str, ...]


def declared_services(source, documents, service=None, namespace=None):
    if not documents or (source != "kubernetes" and len(documents) != 1):
        raise DeclarationError("Unexpected number of input documents")
    document = documents[0]
    if source == "openapi":
        paths = mapping(mapping(document).get("paths"))
        operations = []
        for path, item in paths.items():
            if path.startswith("x-"):
                continue
            fields = mapping(item)
            if "$ref" in fields:
                raise DeclarationError("Referenced OpenAPI path items are unsupported")
            operations.extend(
                http_operation(key, path) for key in fields if key.upper() in HTTP_METHODS
            )
        return [_declaration(service, operations)]
    if source == "routes":
        rows = document if isinstance(document, list) else mapping(document).get("routes")
        operations = [
            http_operation(mapping(row).get("method"), row.get("path"))
            for row in sequence(rows)
        ]
        return [_declaration(service, operations)]
    if source == "protobuf":
        operations = []
        for file in sequence(mapping(document).get("file")):
            file = mapping(file)
            package = file.get("package", "")
            if package:
                identifier(package, 160)
            elif package != "":
                raise DeclarationError("Invalid protobuf package")
            for descriptor in sequence(file.get("service", [])):
                descriptor = mapping(descriptor)
                name = identifier(descriptor.get("name"), 160)
                qualified = f"{package}.{name}" if package else name
                operations.extend(
                    operation(f"/{qualified}/{identifier(mapping(method).get('name'), 160)}")
                    for method in sequence(descriptor.get("method", []))
                )
        return [_declaration(service, operations)]
    if source == "compose":
        compose = mapping(document)
        if "include" in compose:
            raise DeclarationError("Compose includes are unsupported")
        return [_declaration(name, []) for name in sorted(mapping(compose.get("services")))]
    if source == "kubernetes":
        names = set()
        pending = list(documents)
        while pending:
            resource = pending.pop()
            if resource is None:
                continue
            resource = mapping(resource)
            kind = resource.get("kind")
            if kind in ("List", "ServiceList"):
                items = sequence(resource.get("items"))
                if kind == "ServiceList":
                    items = [{"kind": "Service", **mapping(item)} for item in items]
                pending.extend(items)
            elif kind == "Service":
                metadata = mapping(resource.get("metadata"))
                resource_namespace = metadata.get("namespace")
                if resource_namespace is not None and identifier(resource_namespace) != namespace:
                    raise DeclarationError("Kubernetes service namespace differs from DISCOVERY_NAMESPACE")
                names.add(identifier(metadata.get("name")))
        return [_declaration(name, []) for name in sorted(names)]
    raise DeclarationError("Unsupported declaration source")


def _declaration(service, operations):
    normalized = tuple(sorted(set(operations)))
    if len(normalized) > MAX_OPERATIONS:
        raise DeclarationError("Too many operations")
    return Declaration(identifier(service), normalized)
