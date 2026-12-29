import os
import unittest
from unittest import mock

from pydantic import ValidationError

import core.paths
from core.settings import INFRA_NETWORK_NAME
from runtimes.base import RegistryMirror
from tools.registry_proxy import (
    CONFIG_LABEL,
    LOCAL_CONTAINER_NAME,
    RegistryProxyTool,
    RegistryProxyToolSpec,
    cache_container_name,
)

HUB_CACHE = cache_container_name("docker.io")


class RegistryProxyStartTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old_output_dir = core.paths._output_dir
        self.addCleanup(setattr, core.paths, "_output_dir", self._old_output_dir)

    def start(self, output_dir: str = "/out", **spec) -> tuple[list, dict[str, dict]]:
        """Mirrors, and arguments of the started containers by name."""
        core.paths._output_dir = output_dir
        started: dict[str, dict] = {}

        def ensure(**kwargs):
            started[kwargs["name"]] = kwargs
            ip = f"10.250.0.{len(started) + 1}"
            container = mock.Mock()
            container.attrs = {
                "NetworkSettings": {"Networks": {INFRA_NETWORK_NAME: {"IPAddress": ip}}}
            }
            return container

        tool = RegistryProxyTool(RegistryProxyToolSpec(**spec))
        with (
            mock.patch(
                "tools.registry_proxy.ensure_docker_container", side_effect=ensure
            ),
            mock.patch(
                "tools.registry_proxy.ensure_container_connected",
                side_effect=lambda c, _: c,
            ),
            mock.patch("tools.registry_proxy.requests.Session"),
        ):
            return tool._start(), started

    def test_mirrors(self):
        mirrors, started = self.start(registries=["quay.io", "docker.io"])
        self.assertEqual(
            mirrors,
            [
                RegistryMirror("localhost:5000", "10.250.0.2:5000"),
                RegistryMirror("docker.io", "10.250.0.3:5000"),
                RegistryMirror("quay.io", "10.250.0.4:5000"),
            ],
        )
        self.assertEqual(
            list(started),
            [LOCAL_CONTAINER_NAME, HUB_CACHE, cache_container_name("quay.io")],
        )
        for container in started.values():
            self.assertEqual(container["network"], INFRA_NETWORK_NAME)

    def test_local_registry(self):
        mirrors, started = self.start(local_port=5001)
        self.assertEqual(mirrors[0].registry, "localhost:5001")
        local = started.pop(LOCAL_CONTAINER_NAME)
        # Published on the loopback only
        self.assertEqual(local["ports"], {"5000/tcp": ("127.0.0.1", 5001)})
        # A pull-through cache refuses the pushes
        self.assertNotIn("REGISTRY_PROXY_REMOTEURL", local["environment"])
        for cache in started.values():
            self.assertIsNone(cache["ports"])

    def test_cache_environment(self):
        auth = {"registry": "docker.io", "username": "me", "password_env": "TOKEN"}
        with mock.patch.dict(os.environ, {"TOKEN": "secret"}):
            _, started = self.start(registries=["quay.io"], auth=[auth])
        hub = started[HUB_CACHE]["environment"]
        self.assertEqual(
            hub["REGISTRY_PROXY_REMOTEURL"], "https://registry-1.docker.io"
        )
        self.assertEqual(hub["REGISTRY_PROXY_USERNAME"], "me")
        self.assertEqual(hub["REGISTRY_PROXY_PASSWORD"], "secret")
        quay = started[cache_container_name("quay.io")]["environment"]
        self.assertEqual(quay["REGISTRY_PROXY_REMOTEURL"], "https://quay.io")
        self.assertNotIn("REGISTRY_PROXY_PASSWORD", quay)

    def test_volumes_in_output_dir(self):
        _, started = self.start(registries=["example.com:5000"])
        self.assertEqual(
            [path for c in started.values() for path in c["volumes"]],
            [
                "/out/registry-proxy/local",
                "/out/registry-proxy/caches/docker.io",
                "/out/registry-proxy/caches/example.com_5000",
            ],
        )

    def test_config_hash(self):
        def label(name: str, *args, **spec) -> str:
            return self.start(*args, **spec)[1][name]["labels"][CONFIG_LABEL]

        for name in (LOCAL_CONTAINER_NAME, HUB_CACHE):
            self.assertEqual(label(name), label(name))
            self.assertNotEqual(label(name), label(name, "/other"))
        self.assertNotEqual(
            label(LOCAL_CONTAINER_NAME), label(LOCAL_CONTAINER_NAME, local_port=5001)
        )


class RegistryProxyToolTest(unittest.TestCase):
    def test_exited_registry(self):
        container = mock.Mock(status="exited")
        container.name = HUB_CACHE
        with self.assertRaisesRegex(RuntimeError, f"{HUB_CACHE} exited.*upstream"):
            RegistryProxyTool(RegistryProxyToolSpec())._wait_ready(container)

    def test_uses_infra_network(self):
        self.assertTrue(RegistryProxyTool(RegistryProxyToolSpec()).uses_infra_network)
        self.assertFalse(
            RegistryProxyTool(RegistryProxyToolSpec(clusters=[])).uses_infra_network
        )

    def test_invalid_spec(self):
        auth = {"registry": "auth.docker.io", "username": "u", "password_env": "P"}
        for spec in (
            {"registries": ["https://quay.io"]},
            {"registries": ["../quay.io"]},
            {"auth": [auth]},
            {"local_port": 0},
        ):
            with self.subTest(spec=spec), self.assertRaises(ValidationError):
                RegistryProxyToolSpec(**spec)

    def test_mirrors_of_selected_clusters(self):
        tool = RegistryProxyTool(RegistryProxyToolSpec(clusters=["rome"]))
        tool.mirrors = [RegistryMirror("docker.io", "10.250.0.3:5000")]
        rome, milan = mock.Mock(), mock.Mock()
        rome.name, milan.name = "rome", "milan"
        for runtime in (rome, milan):
            tool.pre_cluster_init(mock.Mock(), runtime, mock.Mock())
        rome.set_registry_mirrors.assert_called_once_with(tool.mirrors)
        milan.set_registry_mirrors.assert_not_called()

    def test_teardown(self):
        containers = [mock.Mock(), mock.Mock()]
        with mock.patch(
            "tools.registry_proxy.get_containers_by_label", return_value=containers
        ) as get:
            RegistryProxyTool(RegistryProxyToolSpec()).teardown()
        get.assert_called_once_with(CONFIG_LABEL)
        for container in containers:
            container.remove.assert_called_once_with(force=True)


if __name__ == "__main__":
    unittest.main()
