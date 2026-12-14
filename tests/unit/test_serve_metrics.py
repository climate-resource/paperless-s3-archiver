"""
Serving the textfile metrics where there is no node_exporter to read them
"""

import threading
import urllib.request
from argparse import Namespace
from http.server import ThreadingHTTPServer

import pytest

from paperless_s3_archiver.commands import serve_metrics
from paperless_s3_archiver.commands.serve_metrics import render
from paperless_s3_archiver.config import Config
from paperless_s3_archiver.observability import Metric, write_metrics


def _write(cfg: Config, job: str, name: str, value: float) -> None:
    write_metrics(cfg, job=job, metrics=[Metric(name=name, help_text="h", metric_type="gauge", value=value)])


class TestRender:
    def test_concatenates_every_jobs_file(self, cfg: Config):
        _write(cfg, "ingest", "paperless_ingest_last_run_status", 1)
        _write(cfg, "export", "paperless_export_last_run_status", 0)
        text = render(cfg, cfg.metrics_dir)
        assert 'paperless_ingest_last_run_status{entity="crs"} 1' in text
        assert 'paperless_export_last_run_status{entity="crs"} 0' in text

    def test_says_when_each_job_last_wrote(self, cfg: Config):
        _write(cfg, "ingest", "paperless_ingest_last_run_status", 1)
        text = render(cfg, cfg.metrics_dir)
        series = 'paperless_archive_metrics_written_timestamp_seconds{entity="crs",archive_job="ingest"}'
        assert series in text

    def test_ignores_another_entitys_files(self, cfg: Config):
        cfg.metrics_dir.mkdir(parents=True)
        (cfg.metrics_dir / "paperless_cr_ingest.prom").write_text('x{entity="cr"} 1\n', encoding="utf-8")
        assert render(cfg, cfg.metrics_dir) == ""

    def test_is_empty_before_any_job_ran(self, cfg: Config):
        cfg.metrics_dir.mkdir(parents=True)
        assert render(cfg, cfg.metrics_dir) == ""


class TestServer:
    @pytest.fixture
    def served(self, cfg: Config, monkeypatch: pytest.MonkeyPatch):
        _write(cfg, "ingest", "paperless_ingest_last_run_status", 1)
        servers: list[ThreadingHTTPServer] = []
        real = serve_metrics.ThreadingHTTPServer

        def capture(*args, **kwargs):
            server = real(*args, **kwargs)
            servers.append(server)
            return server

        monkeypatch.setattr(serve_metrics, "ThreadingHTTPServer", capture)
        thread = threading.Thread(
            target=serve_metrics.cmd_serve_metrics,
            args=(cfg, Namespace(bind="127.0.0.1", port=0)),
            daemon=True,
        )
        thread.start()
        while not servers:
            pass
        yield f"http://127.0.0.1:{servers[0].server_address[1]}"
        servers[0].shutdown()
        thread.join(timeout=5)

    def test_serves_metrics(self, served: str):
        with urllib.request.urlopen(f"{served}/metrics", timeout=5) as resp:  # noqa: S310
            assert resp.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            assert b'paperless_ingest_last_run_status{entity="crs"} 1' in resp.read()

    def test_refuses_other_paths(self, served: str):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{served}/admin", timeout=5)  # noqa: S310
        assert excinfo.value.code == 404
