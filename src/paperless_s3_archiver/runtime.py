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
import json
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

BREAKGLASS_HANDOFF = "breakglass_last_login.json"
"""The file an external runtime's helper writes, and the shape the docker runtime prints."""

HANDOFF_MAX_AGE = dt.timedelta(minutes=15)
"""How old the break-glass handoff may be. It is written seconds before it is read."""

BREAKGLASS_QUERY = """
import json, time
from django.contrib.auth import get_user_model
user = get_user_model().objects.filter(username={username}).first()
if user is None:
    raise SystemExit("no user named " + {username})
print(json.dumps({{
    "username": user.username,
    "last_login": user.last_login.timestamp() if user.last_login else None,
    "written_at": time.time(),
}}))
"""
"""
Run by paperless's `manage.py shell`, because the API does not serialise
`last_login`: the user list paperless serves has no field for it.
"""


def parse_breakglass(text: str, username: str) -> float:
    """
    Read a break-glass answer and check it is about the right account

    Parameters
    ----------
    text
        The JSON object `BREAKGLASS_QUERY` prints.
    username
        The account that was asked about.

    Returns
    -------
    :
        The last login as a Unix time, or 0.0 if the account never logged in.

    Raises
    ------
    ValueError
        If the answer is malformed or about another account.
    """
    answer = json.loads(text)
    if not isinstance(answer, dict) or answer.get("username") != username:
        raise ValueError(f"the break-glass answer is not about '{username}': {text!r}")
    last_login = answer.get("last_login")
    return float(last_login) if last_login is not None else 0.0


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

    def breakglass_last_login(self, username: str) -> float:
        """
        When the break-glass account last logged in

        Parameters
        ----------
        username
            The break-glass account's username.

        Returns
        -------
        :
            A Unix time, or 0.0 if it never has. Raises rather than guess, because
            a made-up 0 would hide exactly the login this exists to catch.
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

    def breakglass_last_login(self, username: str) -> float:
        """
        Ask paperless's database through `manage.py shell` in the webserver container

        Parameters
        ----------
        username
            The break-glass account's username.

        Returns
        -------
        :
            A Unix time, or 0.0 if the account never logged in.

        Raises
        ------
        subprocess.CalledProcessError
            If the query fails, including when there is no such account.
        ValueError
            If the answer is malformed or about another account.
        """
        proc = subprocess.run(  # noqa: S603
            [
                self._docker(),
                "compose",
                "--project-directory",
                str(self.compose_dir),
                "exec",
                "-T",
                "webserver",
                "python3",
                "manage.py",
                "shell",
                "-c",
                BREAKGLASS_QUERY.format(username=json.dumps(username)),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        return parse_breakglass(proc.stdout.strip().splitlines()[-1], username)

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


class StaleHandoff(Exception):
    """
    A fact the external runtime was promised is missing or old

    Raised instead of reporting a default, for the same reason as `StaleExport`.
    """


class ExternalRuntime:
    """
    paperless run by something else, which also runs the exporter

    On Kubernetes the jobs run in their own pods, holding credentials the
    application pod never sees, and reaching into another pod to run a
    management command would need exec rights on it. Instead the export Job
    runs `document_exporter` in an init container from the paperless image,
    writing to the same volume, and this runtime only checks that it did.
    The status Job does the same for the break-glass login, which only the
    database holds: an init container writes `BREAKGLASS_HANDOFF` into
    `handoff_dir`.
    """

    def __init__(self, *, export_dir: Path, max_age_hours: int, handoff_dir: Path | None = None) -> None:
        self.export_dir = export_dir
        self.max_age = dt.timedelta(hours=max_age_hours)
        self.handoff_dir = handoff_dir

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

    def breakglass_last_login(self, username: str) -> float:
        """
        Read what the status Job's init container wrote

        Parameters
        ----------
        username
            The break-glass account's username.

        Returns
        -------
        :
            A Unix time, or 0.0 if the account never logged in.

        Raises
        ------
        StaleHandoff
            When the file is missing or older than `HANDOFF_MAX_AGE`.
        ValueError
            If the answer is malformed or about another account.
        """
        if self.handoff_dir is None:
            raise StaleHandoff("the external runtime has no handoff directory")
        path = self.handoff_dir / BREAKGLASS_HANDOFF
        if not path.is_file():
            raise StaleHandoff(f"{path} does not exist, so nothing asked paperless's database")
        written = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.UTC)
        age = dt.datetime.now(dt.UTC) - written
        if age > HANDOFF_MAX_AGE:
            raise StaleHandoff(f"{path} was written {age} ago, more than {HANDOFF_MAX_AGE}")
        return parse_breakglass(path.read_text(encoding="utf-8"), username)


def get_runtime(  # noqa: PLR0913 -- one per thing a runtime may need from the config
    *,
    name: str,
    entity: str,
    compose_dir: Path | None,
    export_dir: Path | None = None,
    export_max_age_hours: int = 6,
    handoff_dir: Path | None = None,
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
    handoff_dir
        Where the external runtime's helpers leave what only the database holds.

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
        return ExternalRuntime(
            export_dir=export_dir, max_age_hours=export_max_age_hours, handoff_dir=handoff_dir
        )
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
        handoff_dir=cfg.handoff_dir,
    )
