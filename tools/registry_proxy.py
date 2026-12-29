"""Registry proxy tool: image caches and local registry for the nodes."""

import hashlib
import json
import os
import re
import time
from typing import List, Optional

import requests
from docker.models.containers import Container
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.log import get_logger
from core.paths import output_path
from core.settings import INFRA_NETWORK_NAME
from core.types import Settings
from runtimes.base import RegistryMirror
from tools.base import (
    AnyCNI,
    AnyRuntime,
    BaseTool,
    BaseToolSpec,
    check_known_clusters,
)
from utils.docker_utils import (
    ensure_container_connected,
    ensure_docker_container,
    get_containers_by_label,
)

log = get_logger(__name__)


# Local registry, the only one accepting pushes
LOCAL_CONTAINER_NAME = "testbench-registry-local"
# Caches: one container per upstream registry (see cache_container_name)
CACHE_CONTAINER_PREFIX = "testbench-registry-cache-"
CONTAINER_PORT = 5000
# On every container of the tool
CONFIG_LABEL = "testbench.registry-proxy/config-hash"
# Data of the registries, persisted across runs in the output directory
LOCAL_SUBDIR = ("registry-proxy", "local")
CACHES_SUBDIR = ("registry-proxy", "caches")

DOCKER_HUB = "docker.io"
# API host of the registries, when it is not the one of the image names
UPSTREAM_HOSTS = {DOCKER_HUB: "registry-1.docker.io"}

# Host, optionally with a port
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]+)?$")


def _path_name(registry: str) -> str:
    """`registry` as part of a container or directory name (no colons)."""
    return registry.replace(":", "_")


def cache_container_name(registry: str) -> str:
    """Name of the container caching `registry`."""
    return CACHE_CONTAINER_PREFIX + _path_name(registry)


class RegistryAuth(BaseModel):
    """Credentials for an upstream registry."""

    model_config = ConfigDict(extra="forbid")

    # Registry host, as in the image names (Docker Hub: docker.io)
    registry: str
    username: str
    # Name of the environment variable holding the password/token: secrets
    # are not written in the configuration
    password_env: str


class RegistryProxyToolSpec(BaseToolSpec):
    # Clusters whose nodes use the registries (default: all)
    clusters: Optional[List[str]] = None
    image: str = "registry:3"
    # Registries cached besides Docker Hub (always cached). The nodes pull
    # directly from the others.
    registries: List[str] = Field(
        default_factory=lambda: ["registry.k8s.io", "quay.io", "ghcr.io", "gcr.io"]
    )
    # Port of the local registry on the loopback interface of the host: the
    # images are pushed to, and used in the pods as, localhost:<port>/<image>
    local_port: int = Field(default=5000, ge=1, le=65535)
    # Credentials used by the caches for the upstream registries (e.g. to
    # avoid the Docker Hub pull rate limit)
    auth: List[RegistryAuth] = Field(default_factory=list)
    # Seconds to wait for each registry to be ready
    timeout: int = Field(default=120, gt=0)

    @field_validator("registries")
    @classmethod
    def _validate_registries(cls, values: list[str]) -> list[str]:
        # Written into shell scripts, container names and paths
        for value in values:
            if not _HOST_RE.match(value):
                raise ValueError(f"invalid registry host '{value}'")
        return values

    @model_validator(mode="after")
    def _validate_auth(self) -> "RegistryProxyToolSpec":
        cached = self.cached_registries
        names = [a.registry for a in self.auth]
        unknown = sorted(set(names) - set(cached))
        if unknown:
            raise ValueError(
                f"auth: registries not cached {unknown} (cached: {cached})"
            )
        if len(set(names)) != len(names):
            raise ValueError("auth: duplicate registries")
        return self

    @property
    def cached_registries(self) -> list[str]:
        """Docker Hub and `registries`, without duplicates."""
        return list(dict.fromkeys([DOCKER_HUB, *self.registries]))

    def validate_clusters(self, clusters: list[str]) -> None:
        if self.clusters is not None:
            check_known_clusters(self.clusters, clusters)


class RegistryProxyTool(BaseTool[RegistryProxyToolSpec]):
    """
    Runs the official registry image (distribution), shared by every cluster:
    a pull-through cache per upstream registry (an instance caches a single
    upstream, and then refuses the pushes), and a local registry for the
    images pushed by the user. The nodes of the selected clusters use them as
    registry mirrors. The data persist across runs in <output dir>/registry-proxy.
    """

    def __init__(self, spec: RegistryProxyToolSpec) -> None:
        super().__init__(spec)
        self.mirrors: list[RegistryMirror] = []

    def _selected(self, cluster: str) -> bool:
        """Whether the nodes of `cluster` use the registries."""
        return self.spec.clusters is None or cluster in self.spec.clusters

    @property
    def uses_infra_network(self) -> bool:
        return self.spec.clusters != []

    def check_dependencies(self) -> None:
        missing = [
            a.password_env for a in self.spec.auth if a.password_env not in os.environ
        ]
        if missing:
            raise RuntimeError(
                f"registry_proxy: environment variables not set: {missing}"
            )

    def before_all_operations(
        self,
        all_settings: dict[str, Settings],
        all_runtimes: dict[str, AnyRuntime],
        all_cnis: dict[str, AnyCNI],
    ) -> None:
        if not any(self._selected(name) for name in all_runtimes):
            return
        self.mirrors = self._start()

    def pre_cluster_init(
        self, settings: Settings, runtime: AnyRuntime, cni: AnyCNI
    ) -> None:
        if self.mirrors and self._selected(runtime.name):
            runtime.set_registry_mirrors(self.mirrors)

    def teardown(self) -> None:
        # By label: also the caches no longer in the configuration. The data
        # stay in the output directory.
        for container in get_containers_by_label(CONFIG_LABEL):
            log.info("Removing registry", container=container.name)
            container.remove(force=True)

    def _start(self) -> list[RegistryMirror]:
        """Starts the registries, returning them as mirrors for the nodes."""
        local = f"localhost:{self.spec.local_port}"
        containers = {
            local: self._start_registry(
                LOCAL_CONTAINER_NAME,
                output_path(*LOCAL_SUBDIR),
                # Loopback only: the registry has no authentication
                ports={f"{CONTAINER_PORT}/tcp": ("127.0.0.1", self.spec.local_port)},
            )
        }
        for registry in self.spec.cached_registries:
            containers[registry] = self._start_registry(
                cache_container_name(registry),
                output_path(*CACHES_SUBDIR, _path_name(registry)),
                environment=self._cache_environment(registry),
            )
        # Started together, then waited for
        mirrors = [
            RegistryMirror(registry, self._wait_ready(container))
            for registry, container in containers.items()
        ]
        log.info("Local registry ready", push_to=f"{local}/<image>")
        return mirrors

    def _cache_environment(self, registry: str) -> dict[str, str]:
        """Environment variables of the cache of `registry`."""
        host = UPSTREAM_HOSTS.get(registry, registry)
        env = {"REGISTRY_PROXY_REMOTEURL": f"https://{host}"}
        for auth in self.spec.auth:
            if auth.registry == registry:
                env["REGISTRY_PROXY_USERNAME"] = auth.username
                env["REGISTRY_PROXY_PASSWORD"] = os.environ[auth.password_env]
        return env

    def _start_registry(
        self,
        name: str,
        data_dir: str,
        environment: dict[str, str] | None = None,
        ports: dict | None = None,
    ) -> Container:
        """Starts (or reuses) a registry container."""
        # No OpenTelemetry collector: do not try to export the traces
        environment = {"OTEL_TRACES_EXPORTER": "none", **(environment or {})}
        volumes = {data_dir: {"bind": "/var/lib/registry", "mode": "rw"}}
        # The volumes are part of the configuration: a container of another
        # output directory is recreated
        config_hash = hashlib.sha256(
            json.dumps(
                {
                    "image": self.spec.image,
                    "env": environment,
                    "volumes": volumes,
                    "ports": ports,
                    "network": INFRA_NETWORK_NAME,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()[:16]

        log.info("Starting registry", container=name, image=self.spec.image)
        container = ensure_docker_container(
            image=self.spec.image,
            name=name,
            environment=environment,
            network=INFRA_NETWORK_NAME,
            volumes=volumes,
            ports=ports,
            labels={CONFIG_LABEL: config_hash},
        )
        # Disconnected when the infrastructure network is recreated (e.g. new
        # address pool)
        return ensure_container_connected(container, INFRA_NETWORK_NAME)

    def _wait_ready(self, container: Container) -> str:
        """Waits for a registry to be ready, returning its address."""
        session = requests.Session()
        session.trust_env = False  # never through the host proxy settings
        deadline = time.monotonic() + self.spec.timeout
        while True:
            container.reload()
            if container.status == "exited":
                # E.g. a cache whose upstream is unreachable at the start
                raise RuntimeError(
                    f"Registry {container.name} exited: for a cache, check that its "
                    f"upstream registry is reachable (`docker logs {container.name}`)"
                )
            networks = container.attrs["NetworkSettings"]["Networks"]
            ip = networks.get(INFRA_NETWORK_NAME, {}).get("IPAddress")
            if ip:
                address = f"{ip}:{CONTAINER_PORT}"
                try:
                    if session.get(f"http://{address}/v2/", timeout=5).ok:
                        return address
                except requests.RequestException:
                    pass
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"Registry {container.name} not ready after {self.spec.timeout}s"
                )
            time.sleep(1)


module = RegistryProxyTool
spec = RegistryProxyToolSpec
