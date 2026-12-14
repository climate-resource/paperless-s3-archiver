"""
The seam between the archive logic and however paperless happens to be deployed

Almost everything this package does is arithmetic over a config and calls to two
network APIs, and none of that cares how paperless is run. Exactly two things do:
asking the application to produce an export, and asking whether the audit-mode
tunnel is up. Both are behind :class:`Runtime`, implemented for a docker compose
project on the same host and for a deployment that runs the exporter itself.

Keeping them behind an interface is what makes a deployment change a new
implementation rather than a rewrite, and it is what lets the export and metrics
jobs be tested without a container runtime present.
"""

import datetime as dt
import logging
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from paperless_s3_archiver.config import Config

LOG = logging.getLogger("paperless-archive")

#: An export of a few thousand documents with OCR renditions takes minutes, not
#: seconds. Bounded anyway, so a wedged instance fails the nightly job rather
#: than holding it open until the next one starts.
EXPORT_TIMEOUT_SECONDS = 3 * 60 * 60


@runtime_checkable
class Runtime(Protocol):
    """What the archive jobs need from the deployment paperless runs under."""

    def run_document_exporter(self, destination: str) -> None:
        """
        Run paperless's `document_exporter` into a path inside the application

        Parameters
        ----------
        destination
            The destination directory, as the *application* sees it. The caller
            reads the result back through the shared data directory.
        """
        ...

    def tunnel_running(self) -> bool:
        """
        Whether this entity's audit-mode tunnel is currently up

        Returns
        -------
        :
            True while the archive is reachable from the internet.
        """
        ...


class DockerRuntime:
    """
    paperless as a docker compose project on the local host

    The jobs run on the host, outside the compose project, holding credentials
    that never enter a container. Reaching into the project to run a management
    command is therefore an explicit `docker compose exec`, not an in-process
    call.
    """

    def __init__(self, *, entity: str, compose_dir: Path) -> None:
        self.entity = entity
        self.compose_dir = compose_dir

    def run_document_exporter(self, destination: str) -> None:
        """
        Run `document_exporter` in the webserver container

        Parameters
        ----------
        destination
            The destination directory inside the container.

        Raises
        ------
        subprocess.CalledProcessError
            If the exporter exits non-zero.
        """
        subprocess.run(  # noqa: S603
            [
                self._docker(),
                "compose",
                "--project-directory",
                str(self.compose_dir),
                "exec",
                "-T",
                "webserver",
                "document_exporter",
                destination,
                "--split-manifest",
                "--delete",
                "--no-thumbnail",
            ],
            check=True,
            timeout=EXPORT_TIMEOUT_SECONDS,
        )

    def tunnel_running(self) -> bool:
        """
        Whether this entity's cloudflared container is running

        Returns
        -------
        :
            True while the tunnel is up. False on any failure to ask, because a
            metric that cannot be established is reported as "not exposed" and
            the accompanying liveness metric is what catches a broken check.
        """
        try:
            proc = subprocess.run(  # noqa: S603
                [
                    self._docker(),
                    "inspect",
                    "-f",
                    "{{.State.Running}}",
                    f"paperless-{self.entity}-cloudflared",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.error("could not ask docker whether the tunnel is up: %s", exc)
            return False
        return proc.stdout.strip() == "true"

    @staticmethod
    def _docker() -> str:
        """
        The absolute path to the docker binary

        Returns
        -------
        :
            The resolved path.

        Raises
        ------
        FileNotFoundError
            When docker is not on the path, which on this deployment means the
            job is running somewhere it was not meant to.
        """
        found = shutil.which("docker")
        if found is None:
            raise FileNotFoundError("docker is not on PATH, so the compose project cannot be reached")
        return found


class StaleExport(Exception):
    """
    The export the external runtime was promised is missing or old

    Raised instead of uploading. Yesterday's export uploaded as today's would
    make a broken exporter look healthy for as long as nobody compared dates.
    """


class ExternalRuntime:
    """
    paperless run by something else, which also runs the exporter

    On Kubernetes the jobs run in their own pods, holding credentials the
    application pod never sees, and reaching into another pod to run a
    management command would need exec rights on it. Instead the export Job
    runs `document_exporter` in an init container from the paperless image,
    writing to the same volume, and this runtime only checks that it did.
    """

    def __init__(self, *, export_dir: Path, max_age_hours: int) -> None:
        self.export_dir = export_dir
        self.max_age = dt.timedelta(hours=max_age_hours)

    def run_document_exporter(self, destination: str) -> None:
        """
        Check that the exporter already ran into `destination`

        Parameters
        ----------
        destination
            The destination as the application sees it. Only its last component
            is used, to find the same directory under `export_dir`.

        Raises
        ------
        StaleExport
            When the manifest is missing, or older than the configured maximum.
        """
        manifest = self.export_dir / Path(destination).name / "manifest.json"
        if not manifest.is_file():
            raise StaleExport(f"{manifest} does not exist, so the exporter did not run")
        written = dt.datetime.fromtimestamp(manifest.stat().st_mtime, tz=dt.UTC)
        age = dt.datetime.now(dt.UTC) - written
        if age > self.max_age:
            raise StaleExport(
                f"{manifest} was written {age} ago, more than {self.max_age}. "
                "The exporter step did not run before this job"
            )

    def tunnel_running(self) -> bool:
        """
        Whether this entity's audit-mode tunnel is currently up

        Returns
        -------
        :
            Always False. No external deployment has an audit-mode tunnel
            yet. When one does, this asks it instead.
        """
        return False


def get_runtime(
    *,
    name: str,
    entity: str,
    compose_dir: Path | None,
    export_dir: Path | None = None,
    export_max_age_hours: int = 6,
) -> Runtime:
    """
    Build the runtime named in the config

    Parameters
    ----------
    name
        The runtime's name: ``docker`` or ``external``.
    entity
        The entity slug, which names the containers.
    compose_dir
        The compose project directory, required by the docker runtime.
    export_dir
        Where the exporter writes, as this process sees it. Required by the
        external runtime.
    export_max_age_hours
        How old the external runtime's export may be.

    Returns
    -------
    :
        The runtime.

    Raises
    ------
    ValueError
        For an unknown runtime, or one missing what it needs.
    """
    if name == "docker":
        if compose_dir is None:
            raise ValueError("the docker runtime needs `compose_dir` in the config")
        return DockerRuntime(entity=entity, compose_dir=compose_dir)
    if name == "external":
        if export_dir is None:
            raise ValueError("the external runtime needs the export directory")
        return ExternalRuntime(export_dir=export_dir, max_age_hours=export_max_age_hours)
    raise ValueError(f"unknown runtime '{name}'")


def runtime_for(cfg: "Config") -> Runtime:
    """
    The runtime one entity's config asks for

    Parameters
    ----------
    cfg
        The entity's config.

    Returns
    -------
    :
        The runtime.
    """
    return get_runtime(
        name=cfg.runtime,
        entity=cfg.entity,
        compose_dir=cfg.compose_dir,
        export_dir=cfg.export_dir,
        export_max_age_hours=cfg.export_max_age_hours,
    )
