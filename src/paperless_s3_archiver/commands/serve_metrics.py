"""
serve-metrics: expose the jobs' textfile metrics over HTTP

Every job writes its metrics as node_exporter textfiles, which a host's
node_exporter collects. Where there is no node_exporter beside the files -- a
Kubernetes pod, for one -- this serves the same files on a scrape endpoint, so
the jobs themselves stay unchanged and every series keeps its name.
"""

import argparse
import logging
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from paperless_s3_archiver.config import Config

LOG = logging.getLogger("paperless-archive")

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def render(cfg: Config, metrics_dir: Path) -> str:
    """
    Every job's metrics, plus when each job last wrote them

    Parameters
    ----------
    cfg
        The entity's config, for the entity label.
    metrics_dir
        The directory the jobs write their ``.prom`` files to.

    Returns
    -------
    :
        One exposition-format document. The jobs' metric names are disjoint,
        so concatenating their files cannot produce a duplicate series.
    """
    parts: list[str] = []
    stamps: list[str] = []
    for path in sorted(metrics_dir.glob(f"paperless_{cfg.entity}_*.prom")):
        try:
            text = path.read_text(encoding="utf-8")
            mtime = path.stat().st_mtime
        except OSError as exc:
            # Replaced between the glob and the read. The next scrape has it.
            LOG.debug("skipping %s: %s", path, exc)
            continue
        parts.append(text if text.endswith("\n") else text + "\n")
        # `archive_job`, not `job`: a scraper sets `job` itself, and a scraped
        # one would be renamed to `exported_job` on the way in.
        job = path.stem.removeprefix(f"paperless_{cfg.entity}_")
        labels = f'entity="{cfg.entity}",archive_job="{job}"'
        stamps.append(f"paperless_archive_metrics_written_timestamp_seconds{{{labels}}} {mtime}")
    if stamps:
        parts.append(
            "# HELP paperless_archive_metrics_written_timestamp_seconds "
            "Unix time each archive job last wrote its metrics\n"
            "# TYPE paperless_archive_metrics_written_timestamp_seconds gauge\n" + "\n".join(stamps) + "\n"
        )
    return "".join(parts)


class _Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, cfg: Config, **kwargs) -> None:
        self.cfg = cfg
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] not in ("/metrics", "/"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = render(self.cfg, self.cfg.metrics_dir).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        LOG.debug(format, *args)


def cmd_serve_metrics(cfg: Config, args: argparse.Namespace) -> int:
    """
    Serve the metrics directory until killed

    Parameters
    ----------
    cfg
        The entity's config, which names the metrics directory.
    args
        Parsed arguments: ``bind`` and ``port``.

    Returns
    -------
    :
        0 when interrupted.
    """
    server = ThreadingHTTPServer((args.bind, args.port), partial(_Handler, cfg=cfg))
    LOG.info("serving %s on %s:%s", cfg.metrics_dir, args.bind, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
