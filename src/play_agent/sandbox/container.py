"""Per-run Docker container lifecycle (architecture Sec10).

Sec10: "one Docker container per run, mounts restricted to the test file
path and the Playwright output directory -- no access to the rest of the
repository -- network egress restricted to the app-under-test host,
unconditional teardown."

This module makes NO assumptions about how the app-under-test is hosted
(bare process, Docker, deployed elsewhere) -- it only needs a reachable
host:port. This is deliberate: play-agent must stay usable against any
app-under-test, not just ones shaped like the fixture app.

CAVEAT: written without the ability to run Docker locally. The previous
version of this file had a critical bug (network_mode="none" combined
with extra_hosts is self-contradictory -- "no network" plus "resolve this
name" does nothing, and 127.0.0.1 inside a container means the container
itself, never the host). Caught by review, not by running it. Verify
with the smoke test in test_container_integration.py before trusting
this against a real app.
"""
from __future__ import annotations

import concurrent.futures
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self

import docker
from docker.errors import APIError, DockerException, ImageNotFound
from docker.models.containers import Container


class SandboxError(Exception):
    """Infrastructure failure standing up or tearing down the sandbox --
    distinct from a tool result indicating a repair attempt didn't work."""


def _host_user() -> str | None:
    """`uid:gid` of the host user running play-agent, or None where the
    platform has no such concept (Windows).

    The sandbox drops ALL capabilities, including CAP_DAC_OVERRIDE, so a
    root process in the container is no longer exempt from file permission
    checks. The app mount is owned by the host user, so running as root
    would make it unwritable (Vite's config cache, Playwright's
    test-results). Running as the mount's owner keeps cap_drop=ALL intact
    and makes the mount writable without widening privileges.
    """

    if not hasattr(os, "getuid"):
        return None
    return f"{os.getuid()}:{os.getgid()}"


@dataclass(frozen=True)
class SandboxConfig:
    image: str
    app_path: str
    app_host: str
    app_port: int
    output_dir_container: str = "/output"
    app_path_container: str = "/app"
    cpu_limit: float = 2.0
    memory_limit: str = "2g"
    timeout_seconds: int = 120


class Sandbox:
    """A single run's Docker container -- created, used, and torn down as
    a context manager so teardown is unconditional (Sec10) even on error.
    """

    _HOST_GATEWAY_NAME = "host.docker.internal"

    def __init__(self, config: SandboxConfig, run_id: str | None = None) -> None:
        self._config = config
        self._run_id = run_id or str(uuid.uuid4())
        try:
            self._client = docker.from_env()
        except DockerException as e:
            raise SandboxError(f"Docker daemon not reachable: {e}") from e
        self._container: Container | None = None
        self._host_output_dir: Path | None = None

    @property
    def run_id(self) -> str:
        return self._run_id

    def __enter__(self) -> Self:
        self._start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._teardown()

    @property
    def app_url(self) -> str:
        """The app under test's URL as the CONTAINER must reach it (a
        localhost host is rewritten to the Docker host gateway)."""

        return self._resolve_app_url()

    def _resolve_app_url(self) -> str:
        host = self._config.app_host
        if host in ("localhost", "127.0.0.1", "0.0.0.0"):
            host = self._HOST_GATEWAY_NAME
        return f"http://{host}:{self._config.app_port}"

    def _start(self) -> None:
        self._host_output_dir = Path(tempfile.mkdtemp(prefix=f"play-agent-{self._run_id}-"))

        app_path = Path(self._config.app_path).resolve()
        if not app_path.exists():
            raise SandboxError(f"app-under-test path does not exist: {app_path}")

        app_url = self._resolve_app_url()

        try:
            self._container = self._client.containers.run(
                self._config.image,
                detach=True,
                volumes={
                    str(app_path): {"bind": self._config.app_path_container, "mode": "rw"},
                    str(self._host_output_dir): {
                        "bind": self._config.output_dir_container,
                        "mode": "rw",
                    },
                },
                working_dir=self._config.app_path_container,
                user=_host_user(),
                network_mode="bridge",
                extra_hosts={self._HOST_GATEWAY_NAME: "host-gateway"},
                environment={
                    "APP_UNDER_TEST_URL": app_url,
                    # The host uid has no passwd entry or home directory in
                    # the image; npm/npx and Playwright still need a
                    # writable HOME for their caches and logs.
                    "HOME": "/tmp",
                },
                nano_cpus=int(self._config.cpu_limit * 1_000_000_000),
                mem_limit=self._config.memory_limit,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                labels={"play-agent-run-id": self._run_id},
                # Keep the container alive after its default entrypoint would
                # otherwise exit immediately (e.g. python:3.11-slim's default
                # command just drops into a REPL that exits on EOF with no
                # TTY) -- exec_run needs a long-lived process namespace to
                # attach to.
                tty=True,
                stdin_open=True,
            )
        except ImageNotFound as e:
            raise SandboxError(f"sandbox image not found: {self._config.image}") from e
        except APIError as e:
            raise SandboxError(f"failed to start sandbox container: {e}") from e

        self._wait_until_running()

    def _wait_until_running(self, timeout_seconds: float = 10.0) -> None:
        """Block until the container's namespaces are actually live, not
        just created. detach=True from containers.run() only guarantees
        the container has started, not that exec_run can attach to it yet
        -- on a fast host, exec_run can race ahead of the container's own
        init process and fail with a low-level 'setns'/namespace error.
        This was caught by CI's real-Docker integration job, not locally
        (no Docker available to the author) -- the mocked unit tests
        couldn't catch it, since they don't model Docker's actual startup
        timing at all.
        """

        assert self._container is not None  # _start() always sets this first

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            self._container.reload()
            if self._container.status == "running":
                return
            time.sleep(0.1)

        status = self._container.status
        raise SandboxError(
            f"container did not reach running state within {timeout_seconds}s "
            f"(status: {status})"
        )
    def exec_run(self, command: list[str]) -> tuple[int, str]:
        """Run a command inside the already-started container, with a hard
        timeout (Sec10) enforced via a background thread, since the Docker
        SDK's exec_run has no native timeout and would otherwise block
        forever on a hung command -- which would also mean __exit__ (and
        therefore teardown) never runs, breaking the "unconditional
        teardown" guarantee.
        """

        if self._container is None:
            raise SandboxError("sandbox not started")

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                self._container.exec_run,
                command,
                workdir=self._config.app_path_container,
                demux=False,
            )
            try:
                result = future.result(timeout=self._config.timeout_seconds)
            except concurrent.futures.TimeoutError as e:
                raise SandboxError(
                    f"exec timed out after {self._config.timeout_seconds}s: {command}"
                ) from e
            except APIError as e:
                raise SandboxError(f"exec failed in sandbox: {e}") from e

        output = result.output.decode("utf-8", errors="replace") if result.output else ""
        return result.exit_code, output

    @property
    def host_output_dir(self) -> Path:
        if self._host_output_dir is None:
            raise SandboxError("sandbox not started")
        return self._host_output_dir

    def _teardown(self) -> None:
        if self._container is not None:
            try:
                self._container.remove(force=True)
            except APIError:
                pass
            finally:
                self._container = None
        # Output dir intentionally NOT deleted here -- it holds evidence
        # (screenshots, traces, reports) the caller needs after teardown.
        # Cleanup/retention is the caller's responsibility; see
        # architecture Sec17's retention-window policy, which this module
        # does not implement.