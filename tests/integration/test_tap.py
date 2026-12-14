"""
A whole tap run: spool file in, locked object and sidecar out
"""

import hashlib
import json
from argparse import Namespace
from typing import Any

import pytest
import responses

from paperless_s3_archiver.commands.tap import cmd_tap
from paperless_s3_archiver.config import Config
from paperless_s3_archiver.retention import year_end
from paperless_s3_archiver.state import State

TAGS = [
    {"id": 1, "name": "class:receipts"},
    {"id": 2, "name": "class:hr-file"},
    {"id": 3, "name": "class:eu-grant"},
    {"id": 4, "name": "grant:futura"},
    {"id": 5, "name": "class:books"},
]


def _page(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"count": len(results), "next": None, "results": results}


def _original(doc_id: int) -> bytes:
    return f"pretend pdf {doc_id}".encode()


@pytest.fixture
def paperless_api(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    """A stubbed paperless instance holding four documents, and one it hides."""
    monkeypatch.setenv("PAPERLESS_ARCHIVE_API_TOKEN", "test-token")
    documents = {
        10: {"id": 10, "title": "Invoice 1", "tags": [1], "created": "2026-03-04", "added": "2026-03-05"},
        11: {"id": 11, "title": "Personnel note", "tags": [2], "created": "2026-03-04"},
        12: {"id": 12, "title": "Grant report", "tags": [3, 4], "created": "2026-03-04"},
        13: {"id": 13, "title": "Mystery", "tags": [], "created": "2026-03-04"},
    }
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(responses.GET, f"{cfg.api_base}/tags/", json=_page(TAGS))
        for doc_id, doc in documents.items():
            mocked.add(responses.GET, f"{cfg.api_base}/documents/{doc_id}/", json=doc)
            mocked.add(
                responses.GET,
                f"{cfg.api_base}/documents/{doc_id}/metadata/",
                json={
                    "original_checksum": hashlib.md5(_original(doc_id), usedforsecurity=False).hexdigest(),
                    "original_filename": f"upload-{doc_id}.pdf",
                },
            )
            mocked.add(responses.GET, f"{cfg.api_base}/documents/{doc_id}/download/", body=_original(doc_id))
        mocked.add(responses.GET, f"{cfg.api_base}/documents/99/", status=404, json={"detail": "Not found."})
        yield mocked


def _spool(cfg: Config, doc_id: int, filename: str, **extra: Any) -> None:
    """Write a spool job as the post-consume hook would."""
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    (cfg.spool_dir / f"{doc_id}.json").write_text(
        json.dumps(
            {
                "document_id": doc_id,
                # Where paperless put the file at consumption. The tap must not
                # rely on it: the filename format moves the file on every edit.
                "document_source_path": f"/usr/src/paperless/media/documents/originals/{filename}",
                "document_original_filename": filename,
                **extra,
            }
        ),
        encoding="utf-8",
    )


def _job(cfg: Config, doc_id: int) -> dict[str, Any]:
    return json.loads((cfg.spool_dir / f"{doc_id}.json").read_text(encoding="utf-8"))


def _ingest_metrics(cfg: Config) -> str:
    return (cfg.metrics_dir / "paperless_crs_ingest.prom").read_text(encoding="utf-8")


def _events(cfg: Config) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in (cfg.journal_dir / "tap.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def _keys(client: Any, cfg: Config) -> set[str]:
    listing = client.list_objects_v2(Bucket=cfg.bucket)
    return {obj["Key"] for obj in listing.get("Contents", [])}


class TestTap:
    def test_archives_a_classified_document_and_its_sidecar(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        assert cmd_tap(cfg, Namespace()) == 0

        keys = _keys(locked_bucket, cfg)
        assert len(keys) == 2
        document = next(k for k in keys if not k.endswith(".json"))
        assert document.startswith("documents/2026/")
        assert f"{document}.json" in keys

    def test_the_object_is_locked_until_the_class_says(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())

        document = next(k for k in _keys(locked_bucket, cfg) if not k.endswith(".json"))
        head = locked_bucket.head_object(Bucket=cfg.bucket, Key=document)
        # receipts is 9 years on the document-year clock, and the document is 2026.
        assert head["ObjectLockRetainUntilDate"] == year_end(2035)
        assert head["ObjectLockMode"] == "COMPLIANCE"

    def test_the_key_is_the_content_hash(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())

        document = next(k for k in _keys(locked_bucket, cfg) if not k.endswith(".json"))
        expected = hashlib.sha256(b"pretend pdf 10").hexdigest()
        assert document == f"documents/2026/{expected}"

    def test_the_sidecar_explains_the_date(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())

        sidecar_key = next(k for k in _keys(locked_bucket, cfg) if k.endswith(".json"))
        sidecar = json.loads(locked_bucket.get_object(Bucket=cfg.bucket, Key=sidecar_key)["Body"].read())
        assert sidecar["retention_class"] == "receipts"
        assert sidecar["retention_basis"].startswith("§ 147")
        assert sidecar["paperless_document_id"] == 10
        assert sidecar["retain_until"] == year_end(2035).isoformat()
        assert "document year 2026 + 9" in sidecar["explanation"]

    def test_a_never_archived_class_is_indexed_and_not_written(
        self, cfg: Config, locked_bucket, paperless_api
    ):
        # The boundary the whole design exists to hold: personnel material is
        # searchable in paperless and never reaches the bucket.
        _spool(cfg, 11, "personnel.pdf")
        assert cmd_tap(cfg, Namespace()) == 0
        assert _keys(locked_bucket, cfg) == set()

    def test_an_unclassified_document_is_not_written(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 13, "mystery.pdf")
        assert cmd_tap(cfg, Namespace()) == 0
        assert _keys(locked_bucket, cfg) == set()

    def test_reads_the_original_through_the_api_not_the_consume_time_path(
        self, cfg: Config, locked_bucket, paperless_api
    ):
        # Nothing exists at the path the hook recorded, as after a rename.
        _spool(cfg, 10, "invoice.pdf")
        assert cmd_tap(cfg, Namespace()) == 0
        document = next(k for k in _keys(locked_bucket, cfg) if not k.endswith(".json"))
        body = locked_bucket.get_object(Bucket=cfg.bucket, Key=document)["Body"].read()
        assert body == _original(10)

    def test_refuses_an_original_that_does_not_match_paperless_checksum(
        self, cfg: Config, locked_bucket, paperless_api
    ):
        paperless_api.replace(
            responses.GET,
            f"{cfg.api_base}/documents/10/metadata/",
            json={"original_checksum": "0" * 32},
        )
        _spool(cfg, 10, "invoice.pdf")
        assert cmd_tap(cfg, Namespace()) == 1
        assert _keys(locked_bucket, cfg) == set()
        assert (cfg.spool_dir / "10.json").exists()

    def test_a_grant_document_uses_the_grants_period(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 12, "grant.pdf")
        cmd_tap(cfg, Namespace())

        document = next(k for k in _keys(locked_bucket, cfg) if not k.endswith(".json"))
        head = locked_bucket.head_object(Bucket=cfg.bucket, Key=document)
        # futura: final payment 2030 + 5, and the 2026 document year is ignored.
        assert head["ObjectLockRetainUntilDate"] == year_end(2035)

    def test_the_sidecar_carries_paperless_own_original_filename(
        self, cfg: Config, locked_bucket, paperless_api
    ):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())
        sidecar_key = next(k for k in _keys(locked_bucket, cfg) if k.endswith(".json"))
        sidecar = json.loads(locked_bucket.get_object(Bucket=cfg.bucket, Key=sidecar_key)["Body"].read())
        assert sidecar["original_filename"] == "upload-10.pdf"

    def test_a_processed_job_leaves_the_spool(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())
        assert list(cfg.spool_dir.glob("*.json")) == []

    def test_a_failed_job_stays_in_the_spool_for_the_next_run(
        self, cfg: Config, locked_bucket, paperless_api
    ):
        # Completeness is the point: a document must never be quietly dropped.
        paperless_api.replace(responses.GET, f"{cfg.api_base}/documents/10/download/", status=500)
        _spool(cfg, 10, "invoice.pdf")
        assert cmd_tap(cfg, Namespace()) == 1
        assert (cfg.spool_dir / "10.json").exists()

    def test_writes_its_metrics_even_when_a_job_failed(self, cfg: Config, locked_bucket, paperless_api):
        # A job that fails silently and a job that never ran look identical to
        # an alert rule otherwise.
        cfg.spool_dir.mkdir(parents=True, exist_ok=True)
        (cfg.spool_dir / "10.json").write_text("not json at all", encoding="utf-8")
        assert cmd_tap(cfg, Namespace()) == 1

        assert 'paperless_ingest_last_run_status{entity="crs"} 0' in _ingest_metrics(cfg)

    def test_counts_each_outcome(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        _spool(cfg, 11, "personnel.pdf")
        _spool(cfg, 13, "mystery.pdf")
        assert cmd_tap(cfg, Namespace()) == 0

        text = _ingest_metrics(cfg)
        assert 'paperless_ingest_archived_total{entity="crs"} 1.0' in text
        assert 'paperless_ingest_rejected_total{entity="crs"} 1.0' in text
        assert 'paperless_ingest_indexed_not_archived_total{entity="crs"} 1.0' in text

    def test_journals_every_decision_including_the_refusals(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        _spool(cfg, 11, "personnel.pdf")
        _spool(cfg, 13, "mystery.pdf")
        cmd_tap(cfg, Namespace())

        assert {e["event"] for e in _events(cfg)} == {"archived", "indexed_not_archived", "pending"}


class TestPending:
    """A fresh upload is classified after it is consumed, so it has to wait."""

    def test_an_unclassified_document_stays_in_the_spool(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 13, "mystery.pdf")
        cmd_tap(cfg, Namespace())
        assert (cfg.spool_dir / "13.json").exists()
        assert "pending_since" in _job(cfg, 13)

    def test_is_archived_once_somebody_classifies_it(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 13, "mystery.pdf")
        cmd_tap(cfg, Namespace())
        assert _keys(locked_bucket, cfg) == set()

        paperless_api.replace(
            responses.GET,
            f"{cfg.api_base}/documents/13/",
            json={"id": 13, "title": "Mystery, filed", "tags": [5], "created": "2026-03-04"},
        )
        assert cmd_tap(cfg, Namespace()) == 0
        document = next(k for k in _keys(locked_bucket, cfg) if not k.endswith(".json"))
        head = locked_bucket.head_object(Bucket=cfg.bucket, Key=document)
        assert head["ObjectLockRetainUntilDate"] == year_end(2037)  # books: 2026 + 11
        assert not (cfg.spool_dir / "13.json").exists()

    def test_two_classes_wait_as_well(self, cfg: Config, locked_bucket, paperless_api):
        paperless_api.replace(
            responses.GET,
            f"{cfg.api_base}/documents/13/",
            json={"id": 13, "title": "Both", "tags": [1, 5], "created": "2026-03-04"},
        )
        _spool(cfg, 13, "both.pdf")
        assert cmd_tap(cfg, Namespace()) == 0
        assert _keys(locked_bucket, cfg) == set()
        assert (cfg.spool_dir / "13.json").exists()

    def test_counts_and_journals_a_waiting_document_once(self, cfg: Config, locked_bucket, paperless_api):
        # The tap runs every few minutes; a counter bumped on every run would
        # make an increase alert meaningless.
        _spool(cfg, 13, "mystery.pdf")
        for _ in range(3):
            cmd_tap(cfg, Namespace())
        assert 'paperless_ingest_rejected_total{entity="crs"} 1.0' in _ingest_metrics(cfg)
        assert [e["event"] for e in _events(cfg)] == ["pending"]

    def test_reports_how_many_wait_and_for_how_long(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 13, "mystery.pdf", queued_at=1_000_000.0)
        cmd_tap(cfg, Namespace())
        text = _ingest_metrics(cfg)
        assert 'paperless_ingest_pending_unclassified{entity="crs"} 1.0' in text
        age = next(
            float(line.split()[-1])
            for line in text.splitlines()
            if line.startswith("paperless_ingest_oldest_pending_age_seconds")
        )
        assert age > 1_000_000

    def test_reports_zero_when_nothing_waits(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 10, "invoice.pdf")
        cmd_tap(cfg, Namespace())
        text = _ingest_metrics(cfg)
        assert 'paperless_ingest_pending_unclassified{entity="crs"} 0.0' in text
        assert 'paperless_ingest_oldest_pending_age_seconds{entity="crs"} 0.0' in text


class TestNotFound:
    def test_keeps_a_job_the_api_does_not_show(self, cfg: Config, locked_bucket, paperless_api):
        # Withdrawn, or never granted to the jobs' account: the API cannot tell
        # these apart, so neither may the tap.
        _spool(cfg, 99, "vanished.pdf")
        assert cmd_tap(cfg, Namespace()) == 0
        assert (cfg.spool_dir / "99.json").exists()
        assert 'paperless_ingest_not_found{entity="crs"} 1.0' in _ingest_metrics(cfg)

    def test_journals_it_once(self, cfg: Config, locked_bucket, paperless_api):
        _spool(cfg, 99, "vanished.pdf")
        cmd_tap(cfg, Namespace())
        cmd_tap(cfg, Namespace())
        assert [e["event"] for e in _events(cfg)] == ["not_found"]


class TestForget:
    def test_drops_the_job_on_the_record(self, cfg: Config):
        _spool(cfg, 99, "vanished.pdf")
        assert cmd_tap(cfg, Namespace(forget=99, reason="withdrawn by uploader, ticket 12")) == 0
        assert not (cfg.spool_dir / "99.json").exists()
        (event,) = _events(cfg)
        assert event["event"] == "forgotten"
        assert event["reason"] == "withdrawn by uploader, ticket 12"
        assert event["job"]["document_id"] == 99

    def test_needs_a_reason(self, cfg: Config):
        _spool(cfg, 99, "vanished.pdf")
        assert cmd_tap(cfg, Namespace(forget=99, reason=" ")) == 2
        assert (cfg.spool_dir / "99.json").exists()

    def test_reports_a_document_with_no_job(self, cfg: Config):
        cfg.spool_dir.mkdir(parents=True, exist_ok=True)
        assert cmd_tap(cfg, Namespace(forget=42, reason="typo")) == 1

    def test_leaves_other_documents_alone(self, cfg: Config):
        _spool(cfg, 99, "vanished.pdf")
        _spool(cfg, 13, "mystery.pdf")
        cmd_tap(cfg, Namespace(forget=99, reason="withdrawn"))
        assert (cfg.spool_dir / "13.json").exists()


class TestTapDuringBurnIn:
    def test_writes_governance_and_a_disposable_date(
        self, burn_in_cfg: Config, locked_bucket, paperless_api, monkeypatch
    ):
        monkeypatch.setenv("PAPERLESS_ARCHIVE_API_TOKEN", "test-token")
        _spool(burn_in_cfg, 10, "invoice.pdf")
        assert cmd_tap(burn_in_cfg, Namespace()) == 0

        document = next(k for k in _keys(locked_bucket, burn_in_cfg) if not k.endswith(".json"))
        head = locked_bucket.head_object(Bucket=burn_in_cfg.bucket, Key=document)
        assert head["ObjectLockMode"] == "GOVERNANCE"
        assert head["ObjectLockRetainUntilDate"] < year_end(2035)

    def test_the_sidecar_records_that_it_was_burn_in_output(
        self, burn_in_cfg: Config, locked_bucket, paperless_api, monkeypatch
    ):
        # Nothing counts as archived until it is re-ingested under COMPLIANCE,
        # and the object itself has to say so.
        monkeypatch.setenv("PAPERLESS_ARCHIVE_API_TOKEN", "test-token")
        _spool(burn_in_cfg, 10, "invoice.pdf")
        cmd_tap(burn_in_cfg, Namespace())

        sidecar_key = next(k for k in _keys(locked_bucket, burn_in_cfg) if k.endswith(".json"))
        sidecar = json.loads(
            locked_bucket.get_object(Bucket=burn_in_cfg.bucket, Key=sidecar_key)["Body"].read()
        )
        assert sidecar["burn_in"] is True
        assert sidecar["object_lock_mode"] == "GOVERNANCE"


class TestPermissions:
    @pytest.mark.parametrize(
        ("doc_id", "filename"),
        [(10, "invoice.pdf"), (11, "personnel.pdf")],
        ids=["ordinary", "restricted"],
    )
    def test_the_tap_never_writes_to_paperless(
        self, cfg: Config, locked_bucket, paperless_api, doc_id: int, filename: str
    ):
        # Who may see a document is decided inside paperless, by its own
        # permission model. Personnel material is no exception: the tap reads
        # what a document is and writes nothing back.
        _spool(cfg, doc_id, filename)
        cmd_tap(cfg, Namespace())
        assert {c.request.method for c in paperless_api.calls} == {"GET"}


class TestCorrectionWindow:
    """A classification stands for `correction_days` before anything is locked."""

    DAY = 86_400.0

    @pytest.fixture
    def windowed(self, cfg: Config) -> Config:
        return cfg.model_copy(update={"correction_days": 7})

    def _age(self, cfg: Config, doc_id: int, days: float) -> None:
        """Pretend the tap made its decision `days` ago."""
        job = _job(cfg, doc_id)
        job["decided_at"] -= days * self.DAY
        (cfg.spool_dir / f"{doc_id}.json").write_text(json.dumps(job), encoding="utf-8")

    def test_a_fresh_classification_waits(self, windowed: Config, locked_bucket, paperless_api):
        _spool(windowed, 10, "invoice.pdf")
        assert cmd_tap(windowed, Namespace()) == 0
        assert _keys(locked_bucket, windowed) == set()
        job = _job(windowed, 10)
        assert job["decision"] == {"class": "receipts", "tags": ["class:receipts"], "created": "2026-03-04"}
        assert 'paperless_ingest_holding{entity="crs"} 1.0' in _ingest_metrics(windowed)
        # Waiting out the window is not waiting for a class.
        assert 'paperless_ingest_pending_unclassified{entity="crs"} 0.0' in _ingest_metrics(windowed)
        assert [e["event"] for e in _events(windowed)] == ["holding"]

    def test_still_waits_just_before_the_window_ends(self, windowed: Config, locked_bucket, paperless_api):
        _spool(windowed, 10, "invoice.pdf")
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 6.9)
        cmd_tap(windowed, Namespace())
        assert _keys(locked_bucket, windowed) == set()
        assert [e["event"] for e in _events(windowed)] == ["holding"]

    def test_is_archived_once_the_window_has_passed(self, windowed: Config, locked_bucket, paperless_api):
        _spool(windowed, 10, "invoice.pdf")
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 7.01)
        assert cmd_tap(windowed, Namespace()) == 0
        assert len(_keys(locked_bucket, windowed)) == 2  # the original and its sidecar
        assert not (windowed.spool_dir / "10.json").exists()
        assert 'paperless_ingest_holding{entity="crs"} 0.0' in _ingest_metrics(windowed)

    def test_a_corrected_class_gets_the_whole_window_again(
        self, windowed: Config, locked_bucket, paperless_api
    ):
        _spool(windowed, 10, "invoice.pdf")
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 5)
        paperless_api.replace(
            responses.GET,
            f"{windowed.api_base}/documents/10/",
            json={"id": 10, "title": "Invoice 1", "tags": [5], "created": "2026-03-04"},
        )
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 3)  # eight days since the first decision, three since the second
        cmd_tap(windowed, Namespace())
        assert _keys(locked_bucket, windowed) == set()
        assert _job(windowed, 10)["decision"]["class"] == "books"
        assert [e["event"] for e in _events(windowed)] == ["holding", "holding"]

    def test_a_corrected_date_restarts_it_too(self, windowed: Config, locked_bucket, paperless_api):
        # The date decides the year the lock ends, so it is part of the decision.
        _spool(windowed, 10, "invoice.pdf")
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 8)
        paperless_api.replace(
            responses.GET,
            f"{windowed.api_base}/documents/10/",
            json={"id": 10, "title": "Invoice 1", "tags": [1], "created": "2025-12-30"},
        )
        cmd_tap(windowed, Namespace())
        assert _keys(locked_bucket, windowed) == set()

    def test_taking_the_class_away_restarts_it(self, windowed: Config, locked_bucket, paperless_api):
        _spool(windowed, 10, "invoice.pdf")
        cmd_tap(windowed, Namespace())
        self._age(windowed, 10, 8)
        for tags in ([], [1]):
            paperless_api.replace(
                responses.GET,
                f"{windowed.api_base}/documents/10/",
                json={"id": 10, "title": "Invoice 1", "tags": tags, "created": "2026-03-04"},
            )
            cmd_tap(windowed, Namespace())
        assert _keys(locked_bucket, windowed) == set()
        assert "decided_at" in _job(windowed, 10)

    def test_a_never_archived_class_waits_as_well(self, windowed: Config, locked_bucket, paperless_api):
        # Filing something as personnel by mistake must be as fixable as the
        # other way round: indexing it drops the job.
        _spool(windowed, 11, "note.pdf")
        cmd_tap(windowed, Namespace())
        assert (windowed.spool_dir / "11.json").exists()
        self._age(windowed, 11, 8)
        cmd_tap(windowed, Namespace())
        assert not (windowed.spool_dir / "11.json").exists()
        assert 'paperless_ingest_indexed_not_archived_total{entity="crs"} 1.0' in _ingest_metrics(windowed)

    def test_tells_reconcile_what_it_holds(self, windowed: Config, locked_bucket, paperless_api):
        _spool(windowed, 10, "invoice.pdf")
        _spool(windowed, 12, "report.pdf")
        cmd_tap(windowed, Namespace())
        held = State(windowed).get("holding")
        assert held == {"10": _job(windowed, 10)["decided_at"], "12": _job(windowed, 12)["decided_at"]}

        self._age(windowed, 10, 8)
        cmd_tap(windowed, Namespace())
        assert set(State(windowed).get("holding")) == {"12"}
