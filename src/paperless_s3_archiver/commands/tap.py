"""
tap: drain the spool the post-consume hook writes to, and archive each document

The authoritative path into the archive. A document becomes immutable here once
somebody has classified it, and waits in the spool until then.
"""

import argparse
import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

import requests
from botocore.exceptions import ClientError

from paperless_s3_archiver.archiving import HOLDING, PENDING, ChecksumMismatch, TapContext, archive_document
from paperless_s3_archiver.config import Config
from paperless_s3_archiver.observability import Metric, journal, write_metrics
from paperless_s3_archiver.paperless import DocumentNotFound, PaperlessAPI
from paperless_s3_archiver.retention import Undecidable
from paperless_s3_archiver.s3 import s3_client
from paperless_s3_archiver.state import State

LOG = logging.getLogger("paperless-archive")


def _rewrite(path: Path, job: dict[str, Any]) -> None:
    """Write a spool job back atomically, so a killed run leaves the old one."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(job, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def forget(cfg: Config, *, doc_id: int, reason: str) -> int:
    """
    Drop every spool job for one document, deliberately and on the record

    The only way a job leaves the spool without its document being archived or
    indexed. For a document withdrawn inside its window: deleted in paperless
    before it was classified, so the API can no longer show it.

    Parameters
    ----------
    cfg
        The entity's config.
    doc_id
        The paperless document id whose jobs to drop.
    reason
        Why. Journalled, so the drop is attributable.

    Returns
    -------
    :
        0 if at least one job was dropped, 1 if there was none for that id.
    """
    dropped = 0
    for path in sorted(cfg.spool_dir.glob("*.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if int(job.get("document_id", -1)) != doc_id:
            continue
        journal(cfg, {"event": "forgotten", "document_id": doc_id, "reason": reason, "job": job})
        path.unlink()
        dropped += 1
    if not dropped:
        LOG.error("no spool job for document %s", doc_id)
        return 1
    return 0


def cmd_tap(cfg: Config, args: argparse.Namespace) -> int:
    """
    Archive every document waiting in the spool

    Parameters
    ----------
    cfg
        The entity's config.
    args
        Parsed arguments. ``forget`` and ``reason`` drop a document's jobs
        instead of running the tap.

    Returns
    -------
    :
        1 if any document could not be archived, 0 otherwise. A document still
        waiting for its class, or inside its correction window, is not a
        failure; each is reported as a gauge.
    """
    forget_id = getattr(args, "forget", None)
    if forget_id is not None:
        reason = getattr(args, "reason", "") or ""
        if not reason.strip():
            LOG.error("--forget needs --reason, because the drop is journalled")
            return 2
        return forget(cfg, doc_id=int(forget_id), reason=reason)

    state = State(cfg)
    ctx = TapContext.build(
        client=s3_client(cfg, role="writer"),
        api=PaperlessAPI(api_base=cfg.api_base, entity=cfg.entity),
    )

    now = dt.datetime.now(dt.UTC).timestamp()
    jobs = sorted(p for p in cfg.spool_dir.glob("*.json"))
    failures = 0
    pending: list[float] = []
    holding: dict[str, float] = {}
    not_found = 0
    for path in jobs:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("unreadable spool job %s: %s", path, exc)
            failures += 1
            continue
        try:
            outcome = archive_document(cfg, state=state, ctx=ctx, job=job)
        except DocumentNotFound as exc:
            # Either withdrawn inside its window or not granted to this
            # account. Kept either way: forgetting is a decision for a human
            # (`tap --forget`), because the second case would otherwise lose a
            # document silently.
            not_found += 1
            if "not_found_since" not in job:
                job["not_found_since"] = now
                _rewrite(path, job)
                journal(cfg, {"event": "not_found", "document_id": job.get("document_id"), "error": str(exc)})
            continue
        except (Undecidable, ChecksumMismatch, ClientError, requests.RequestException, OSError) as exc:
            # The job file stays in the spool, so the next run retries it and
            # the document is never quietly dropped. Completeness is the point.
            LOG.error("document %s failed: %s", job.get("document_id"), exc)
            journal(
                cfg,
                {"event": "error", "document_id": job.get("document_id"), "error": str(exc)},
            )
            failures += 1
            continue
        if outcome == HOLDING:
            holding[str(job["document_id"])] = float(job["decided_at"])
            _rewrite(path, job)
            continue
        if outcome == PENDING:
            pending.append(float(job.get("queued_at") or job["pending_since"]))
            _rewrite(path, job)
            continue
        LOG.info("document %s: %s", job.get("document_id"), outcome)
        path.unlink()

    if failures == 0:
        state.set("last_success", now)
    # What reconcile must not count as a gap yet: these are classified and
    # missing from the bucket on purpose.
    state.set("holding", holding)
    state.save()

    write_metrics(
        cfg,
        job="ingest",
        metrics=[
            Metric(
                name="paperless_ingest_last_success_timestamp_seconds",
                help_text="Unix time of the last tap run that archived everything it was given",
                metric_type="gauge",
                value=float(state.get("last_success", 0)),
            ),
            Metric(
                name="paperless_ingest_last_run_status",
                help_text="1 if the last tap run had no failures",
                metric_type="gauge",
                value=0 if failures else 1,
            ),
            Metric(
                name="paperless_ingest_archived_total",
                help_text="Documents written to the immutable bucket",
                metric_type="counter",
                value=float(state.get("archived_total", 0)),
            ),
            Metric(
                name="paperless_ingest_rejected_total",
                help_text="Documents first seen without exactly one valid retention class. They wait",
                metric_type="counter",
                value=float(state.get("rejected_total", 0)),
            ),
            Metric(
                name="paperless_ingest_indexed_not_archived_total",
                help_text="Documents in a class that is indexed but deliberately never archived",
                metric_type="counter",
                value=float(state.get("hr_indexed_total", 0)),
            ),
            Metric(
                name="paperless_ingest_spool_depth",
                help_text="Spool jobs still waiting, including ones a previous run could not complete",
                metric_type="gauge",
                value=float(len(list(cfg.spool_dir.glob("*.json")))),
            ),
            Metric(
                name="paperless_ingest_pending_unclassified",
                help_text="Documents waiting for somebody to give them exactly one retention class",
                metric_type="gauge",
                value=float(len(pending)),
            ),
            Metric(
                name="paperless_ingest_oldest_pending_age_seconds",
                help_text="Age of the oldest document still waiting for a class, 0 when none is",
                metric_type="gauge",
                value=max(0.0, now - min(pending)) if pending else 0.0,
            ),
            Metric(
                name="paperless_ingest_holding",
                help_text="Classified documents waiting out the correction window before they are archived",
                metric_type="gauge",
                value=float(len(holding)),
            ),
            Metric(
                name="paperless_ingest_not_found",
                help_text="Spool jobs whose document the API does not show: withdrawn, or not granted",
                metric_type="gauge",
                value=float(not_found),
            ),
        ],
    )
    return 1 if failures else 0
