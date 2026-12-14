"""
metrics: the facts that are cheap to check often
"""

import argparse
import datetime as dt
import logging
import subprocess

import requests

from paperless_s3_archiver.config import Config
from paperless_s3_archiver.observability import Metric, write_metrics
from paperless_s3_archiver.paperless import MissingToken, PaperlessAPI
from paperless_s3_archiver.runtime import StaleHandoff, runtime_for

LOG = logging.getLogger("paperless-archive")


def cmd_metrics(cfg: Config, args: argparse.Namespace) -> int:
    """
    Report exposure, break-glass logins and liveness

    Parameters
    ----------
    cfg
        The entity's config.
    args
        Parsed arguments. Unused.

    Returns
    -------
    :
        0, or 1 when the break-glass login could not be established. A
        paperless that cannot be reached is reported through
        ``paperless_instance_up`` rather than through the exit status, because
        this job's own failure and the instance being down are different alerts.
        An unknown break-glass login is left out of the metrics rather than
        reported as 0, so the alert on its absence fires instead of nothing.
    """
    del args
    now = dt.datetime.now(dt.UTC)

    exposure_active = 0.0
    remaining = 0.0
    if cfg.public_enabled:
        try:
            runtime = runtime_for(cfg)
            exposure_active = 1.0 if runtime.tunnel_running() else 0.0
        except (ValueError, OSError) as exc:
            LOG.error("could not establish whether the tunnel is up: %s", exc)
            exposure_active = 0.0
        if cfg.public_until:
            until = dt.datetime.fromisoformat(cfg.public_until).replace(tzinfo=dt.UTC)
            remaining = (until - now).total_seconds()

    up = 0.0
    try:
        api = PaperlessAPI(api_base=cfg.api_base, entity=cfg.entity)
        api.get("/documents/", page_size=1, fields="id")
        up = 1.0
    except (requests.RequestException, MissingToken, ValueError) as exc:
        LOG.error("metrics: paperless unreachable: %s", exc)

    # Not from the API: paperless does not serialise `last_login`, so the user
    # list would always say "never".
    breakglass: float | None = None
    try:
        breakglass = runtime_for(cfg).breakglass_last_login(cfg.breakglass_user)
    except (StaleHandoff, ValueError, OSError, subprocess.SubprocessError) as exc:
        LOG.error("metrics: could not establish the break-glass login: %s", exc)

    metrics = [
        Metric(
            name="paperless_public_exposure_active",
            help_text="1 while this entity's Cloudflare Tunnel is running and the archive is "
            "reachable from the internet",
            metric_type="gauge",
            value=exposure_active,
        ),
        Metric(
            name="paperless_public_exposure_seconds_remaining",
            help_text="Seconds until public_until. Negative means the window should already have closed",
            metric_type="gauge",
            value=remaining,
        ),
        Metric(
            name="paperless_instance_up",
            help_text="1 if the paperless API answered",
            metric_type="gauge",
            value=up,
        ),
    ]
    if breakglass is not None:
        metrics.append(
            Metric(
                name="paperless_breakglass_last_login_timestamp_seconds",
                help_text=(
                    "Unix time the break-glass superuser last logged in, 0 if never. "
                    "Any increase is worth noticing. Absent when it could not be established"
                ),
                metric_type="gauge",
                value=breakglass,
            )
        )
    write_metrics(cfg, job="status", metrics=metrics)
    return 0 if breakglass is not None else 1
