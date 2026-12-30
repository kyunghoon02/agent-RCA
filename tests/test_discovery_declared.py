import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from incident_platform.discovery_declared import DeclarationError, declared_services, load_local
from tools import import_discovery


class DeclaredDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def write(self, name, content):
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_http_sources_normalize_to_same_operation(self):
        schema = self.write("api.yaml", "paths:\n  /users/{id}:\n    get: {}\n")
        openapi = declared_services("openapi", load_local(schema, "openapi"), "users")
        routes = declared_services(
            "routes", [[{"method": "get", "path": "/users/:id"}]], "users"
        )
        self.assertEqual(openapi, routes)
        self.assertEqual(routes[0].operations, ("GET /users/{id}",))

    def test_unsafe_input_rejected_without_echo(self):
        for content in (
            'paths: {"/a": {$ref: "https://example.test/private"}}',
            "paths: {}\npaths: {}",
            "paths: &paths {}\nother: *paths",
            "paths: !!python/object/apply:os.system [bad]",
        ):
            with self.subTest(content=content), self.assertRaises(DeclarationError) as error:
                load_local(self.write("api.yaml", content), "openapi")
            self.assertNotIn("example.test", str(error.exception))
            self.assertNotIn("os.system", str(error.exception))

    def test_protobuf_descriptor(self):
        descriptor = {"file": [{"package": "demo", "service": [
            {"name": "Users", "method": [{"name": "Get"}]}
        ]}]}
        result = declared_services("protobuf", [descriptor], "users")
        self.assertEqual(result[0].operations, ("/demo.Users/Get",))

    def test_service_inventories_do_not_infer_operations(self):
        compose = {"services": {"users": {"ports": ["80:80"], "depends_on": ["db"]}, "db": {}}}
        resource = {"kind": "ServiceList", "items": [
            {"metadata": {"name": "db"}},
            {"metadata": {"name": "users"}, "spec": {"ports": [{"port": 80}]}},
        ]}
        inventory = declared_services("compose", [compose])
        self.assertEqual(inventory, declared_services("kubernetes", [resource]))
        self.assertEqual(
            [(item.service, item.operations) for item in inventory], [("db", ()), ("users", ())]
        )

    def test_send_reuses_batch_and_refuses_redirect(self):
        routes = self.write("routes.json", '[{"method":"GET","path":"/users/{id}"}]')
        env = {
            "DISCOVERY_TOKEN": "a" * 32, "DISCOVERY_BACKEND_URL": "http://backend.test:8080",
            "DISCOVERY_ENVIRONMENT": "prod", "DISCOVERY_CLUSTER_ID": "main",
            "DISCOVERY_NAMESPACE": "default", "HTTP_PROXY": "http://unused.test",
        }
        args = [
            "routes", str(routes), "--service", "users", "--version", "v1",
            "--observed-at", "2026-12-31T09:00:00+09:00", "--all-active-versions",
        ]
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(import_discovery.http.client, "HTTPConnection") as factory,
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            connection = factory.return_value
            connection.getresponse.return_value.status = 204
            self.assertEqual(import_discovery.main(args, env), 0)
            factory.assert_not_called()
            self.assertEqual(import_discovery.main([*args, "--send"], env), 0)
            self.assertEqual(import_discovery.main([*args, "--send"], env), 0)
            factory.assert_called_with("backend.test", 8080, timeout=15)
            first, second = connection.request.call_args_list
            self.assertEqual(first, second)
            self.assertEqual(first.args, ("POST", "/v1/discovery/declarations"))
            self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer " + "a" * 32)
            payload = json.loads(first.kwargs["body"])
            self.assertTrue(payload["complete"])
            self.assertEqual(payload["observed_at"], "2026-12-31T00:00:00Z")
            connection.getresponse.return_value.status = 302
            self.assertEqual(import_discovery.main([*args, "--send"], env), 1)
            self.assertEqual(connection.request.call_count, 3)
        self.assertIn("HTTP 302", errors.getvalue())
        self.assertNotIn(env["DISCOVERY_TOKEN"], output.getvalue() + errors.getvalue())

    def test_complete_guard_and_invalid_routes(self):
        schema = self.write("api.yaml", "paths: {}")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(import_discovery.main([
                "openapi", str(schema), "--version", "v1", "--service", "users", "--all-active-versions",
            ], {}), 1)
        self.assertIn("Only routes", errors.getvalue())
        with self.assertRaises(DeclarationError):
            declared_services("routes", [[{"method": "GET", "path": "/a?token=secret"}]], "users")
        with self.assertRaises(DeclarationError):
            declared_services(
                "routes", [[{"method": "GET", "path": f"/p{i}"} for i in range(1001)]], "users"
            )
