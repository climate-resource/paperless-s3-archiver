"""
Archiving one consumed document

This is the authoritative path into the archive. A document becomes immutable
here once it carries exactly one retention class, and once that classification
has stood unchanged for the correction window. Until then it waits.
"""

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from paperless_s3_archiver.config import Config
from paperless_s3_archiver.observability import journal
from paperless_s3_archiver.paperless import PaperlessAPI
from paperless_s3_archiver.retention import (
    AMBIGUOUS,
    UNCLASSIFIED,
    resolve_class,
    retention_for,
)
from paperless_s3_archiver.s3 import put_locked
from paperless_s3_archiver.state import State

#: What :func:`archive_document` reports for a document that has no single class
#: yet. Not a refusal: the job stays in the spool and is retried every run until
#: somebody classifies the document or it is deliberately forgotten.
PENDING = "pending"

#: What :func:`archive_document` reports for a classified document still inside
#: its correction window. Its job stays in the spool, like a pending one.
HOLDING = "holding"

_DAY = 86_400.0


class ChecksumMismatch(Exception):
    """
    The bytes the API served are not the ones paperless recorded at consumption

    Raised before anything is written. Locking a corrupted original for a decade
    is the one outcome worse than not archiving it yet.
    """


@dataclass(frozen=True)
class TapContext:
    """
    What one tap run establishes once and every document in it then uses

    Built at the top of a run rather than per document, because the tag table
    is the same for every job in the spool and reading it is an API round trip.
    """

    client: Any
    """A writer-role S3 client."""

    api: PaperlessAPI
    """The paperless API, asked what each document currently is."""

    tag_names_by_id: dict[int, str]
    """Every tag id mapped to its name, read once per run."""

    @classmethod
    def build(cls, *, client: Any, api: PaperlessAPI) -> "TapContext":
        """
        Establish the run's context from the API

        Parameters
        ----------
        client
            A writer-role S3 client.
        api
            The paperless API.

        Returns
        -------
        :
            The context.
        """
        return cls(
            client=client,
            api=api,
            tag_names_by_id={t["id"]: t["name"] for t in api.all_pages("/tags/")},
        )


def _holding(  # noqa: PLR0913 -- one per input to the decision
    cfg: Config,
    *,
    job: dict[str, Any],
    doc: dict[str, Any],
    class_name: str,
    tag_names: list[str],
    created: str,
) -> bool:
    """
    Whether a classified document is still inside its correction window

    The decision is everything that fixes what happens to the document and when
    its lock ends: the class, the grant and employment tags, and the document
    date. The window runs from the last time the tap saw that decision change,
    so somebody who corrects a classification gets the whole window again for
    the corrected one. The job records the decision and when it was made; the
    caller writes it back to the spool.

    Parameters
    ----------
    cfg
        The entity's config. ``correction_days`` of 0 turns the window off.
    job
        The spool job, gaining ``decision`` and ``decided_at``.
    doc
        The document as the API shows it.
    class_name
        Its one retention class.
    tag_names
        Its tag names.
    created
        Its document date as the API gives it.

    Returns
    -------
    :
        True while the document must wait.
    """
    if cfg.correction_days == 0:
        return False
    prefixes = (cfg.class_tag_prefix, cfg.grant_tag_prefix, cfg.employment_tag_prefix)
    decision = {
        "class": class_name,
        "tags": sorted(name for name in tag_names if name.startswith(prefixes)),
        "created": created,
    }
    now = dt.datetime.now(dt.UTC).timestamp()
    if job.get("decision") != decision:
        job["decision"] = decision
        job["decided_at"] = now
        journal(
            cfg,
            {
                "event": "holding",
                "document_id": int(job["document_id"]),
                "decision": decision,
                "title": doc.get("title"),
                "until": now + cfg.correction_days * _DAY,
            },
        )
        return True
    return now - float(job["decided_at"]) < cfg.correction_days * _DAY


def archive_document(cfg: Config, *, state: State, ctx: TapContext, job: dict[str, Any]) -> str:
    """
    Archive one consumed document, or report that it is still waiting

    Parameters
    ----------
    cfg
        The entity's config.
    state
        The persistent counters, bumped per outcome.
    ctx
        What the run established once: the S3 client, the API, and the lookups.
    job
        The spool job the post-consume hook wrote. A document seen unclassified
        for the first time gains a ``pending_since`` key here, which the caller
        writes back to the spool.

    Returns
    -------
    :
        The outcome: ``archived``, ``indexed`` or :data:`PENDING`.

    Raises
    ------
    Undecidable
        When the document's class needs a date we do not have. The job file
        stays in the spool so the document is never quietly dropped.
    DocumentNotFound
        When the API does not show the document. The job stays too.
    ChecksumMismatch
        When the original the API served is not the one paperless recorded.
    """
    doc_id = int(job["document_id"])
    # The API, not the hook's environment, is the authority on what the document
    # is: a human classifies it after consumption, and the class decides a date
    # we cannot revise afterwards.
    doc = ctx.api.document(doc_id)

    tag_names = [ctx.tag_names_by_id.get(pk, "") for pk in doc.get("tags", [])]
    class_name = resolve_class(cfg, tag_names)

    created = doc.get("created") or doc.get("added") or ""
    doc_year = int(created[:4]) if created[:4].isdigit() else dt.date.today().year

    if class_name in (UNCLASSIFIED, AMBIGUOUS):
        # Nobody has decided what this document is yet, which is the normal
        # state of a fresh upload. It waits in the spool rather than being
        # dropped: a document is classified after it is consumed, and dropping
        # it here would leave every document that was uploaded first and filed
        # second out of the archive. Refusing to *archive* it is still the
        # control that keeps Entgeltunterlagen out, since no class accepts them.
        # Taking the class away restarts the correction window when it comes back.
        job.pop("decision", None)
        job.pop("decided_at", None)
        if "pending_since" not in job:
            job["pending_since"] = dt.datetime.now(dt.UTC).timestamp()
            state.bump("rejected_total")
            journal(
                cfg,
                {
                    "event": "pending",
                    "document_id": doc_id,
                    "reason": class_name,
                    "tags": tag_names,
                    "title": doc.get("title"),
                },
            )
        return PENDING

    if _holding(cfg, job=job, doc=doc, class_name=class_name, tag_names=tag_names, created=created):
        return HOLDING

    spec = cfg.retention_classes[class_name]

    if not spec.archive:
        # Indexed, searchable, backed up through the ordinary backup chain, and
        # deliberately never written to the WORM bucket -- so material we may be
        # obliged to erase under Art. 17 GDPR stays erasable. Recording it here
        # is what lets reconciliation check the bucket in the other direction.
        state.bump("hr_indexed_total")
        journal(
            cfg,
            {
                "event": "indexed_not_archived",
                "document_id": doc_id,
                "class": class_name,
                "title": doc.get("title"),
                "reason": spec.basis,
            },
        )
        return "indexed"

    retain_until, legal_hold, why = retention_for(
        cfg, class_name=class_name, doc_year=doc_year, tag_names=tag_names
    )

    metadata = ctx.api.get(f"/documents/{doc_id}/metadata/")
    payload = ctx.api.original(doc_id)
    recorded = metadata.get("original_checksum") or ""
    # MD5 because it is what paperless records at consumption. It is a check
    # that the bytes survived the trip, not the archive's own integrity claim,
    # which is the SHA-256 below.
    served = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    if recorded and served != recorded:
        raise ChecksumMismatch(
            f"document {doc_id}: the API served an original with MD5 {served}, "
            f"but paperless recorded {recorded} at consumption"
        )
    checksum = hashlib.sha256(payload).hexdigest()
    key = f"documents/{doc_year:04d}/{checksum}"

    sidecar = {
        "entity": cfg.entity,
        "paperless_document_id": doc_id,
        "title": doc.get("title"),
        "correspondent": job.get("document_correspondent") or None,
        "document_type": job.get("document_type") or None,
        "tags": tag_names,
        "retention_class": class_name,
        "retention_basis": spec.basis,
        "created": doc.get("created"),
        "added": doc.get("added"),
        "original_filename": metadata.get("original_filename") or job.get("document_original_filename"),
        "sha256": checksum,
        "size_bytes": len(payload),
        "object_key": key,
        "retain_until": retain_until.isoformat(),
        "legal_hold": legal_hold,
        "object_lock_mode": "GOVERNANCE" if cfg.burn_in else "COMPLIANCE",
        "burn_in": cfg.burn_in,
        "explanation": why,
        "archived_at": dt.datetime.now(dt.UTC).isoformat(),
    }

    put_locked(
        client=ctx.client,
        cfg=cfg,
        key=key,
        body=payload,
        retain_until=retain_until,
        legal_hold=legal_hold,
        content_type="application/octet-stream",
        metadata={"sha256": checksum, "class": class_name},
    )
    put_locked(
        client=ctx.client,
        cfg=cfg,
        key=f"{key}.json",
        body=json.dumps(sidecar, indent=2, sort_keys=True).encode("utf-8"),
        retain_until=retain_until,
        legal_hold=legal_hold,
        content_type="application/json",
    )

    state.bump("archived_total")
    journal(cfg, {"event": "archived", **sidecar})
    return "archived"
