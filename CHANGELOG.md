## paperless-s3-archiver v0.4.0 (2026-12-14)

### Breaking Changes

- `export_retain_years` is split in two. Nightly exports are locked for `export_retain_days` from upload, rather than for years, and need a bucket lifecycle rule on `exports/` to be deleted afterwards. Inventories and retention-extension records keep a years-long lock, now `evidence_retain_years`. Both keys are required. ([#6](https://github.com/climate-resource/paperless-s3-archiver/pull/6))

### Features

- `correction_days` holds a classified document in the spool until its class, grant and employment tags and date have stood unchanged that long, so a wrong classification can still be fixed before it is locked. `reconcile` does not count a held document as a gap until a day after its window. ([#5](https://github.com/climate-resource/paperless-s3-archiver/pull/5))


## paperless-s3-archiver v0.3.0 (2026-12-14)

### Breaking Changes

- The break-glass login is read from paperless's database through the runtime, because the API does not serialise `last_login` and the old metric was always 0. An `external` runtime reads it from `handoff/breakglass_last_login.json`; when it cannot be established the series is left out and `metrics` exits 1. ([#4](https://github.com/climate-resource/paperless-s3-archiver/pull/4))

### Bug Fixes

- Jobs that overlap no longer roll back each other's `state.json`: each save merges its own changes under a lock, through a temporary file of its own. ([#4](https://github.com/climate-resource/paperless-s3-archiver/pull/4))


## paperless-s3-archiver v0.2.1 (2026-12-14)

### Bug Fixes

- Releasing publishes again: the bump workflow now starts the release workflow for its tag, since a tag pushed with the workflow token starts nothing, and the release workflow can be run by hand for a missed tag. ([#3](https://github.com/climate-resource/paperless-s3-archiver/pull/3))


## paperless-s3-archiver v0.2.0 (2026-12-14)

### Breaking Changes

- The tap no longer changes permissions in paperless. It used to give every document of a
  `restricted` class to the `archive-tap` user and grant it to the group named by
  `hr_group`. Now it reads a document and writes nothing back.

  Who may see a document is decided inside paperless, by the instance's own permission
  model. The grant the tap made did the same job twice, and only on the documents the tap
  happened to process. It also failed without a word when the group was missing: the
  default, `hr`, was not a group any deployment actually had.

  `hr_group` is gone from the config. A config that still sets it loads unchanged, because
  unknown top-level keys are ignored. `restricted` stays, and now means only one thing: the
  class is left out of the auditor export. The paperless token the tap uses no longer needs
  write access to documents or read access to groups. `metrics` still reads users, to find
  the break-glass account. ([#1](https://github.com/climate-resource/paperless-s3-archiver/pull/1))
- A document consumed before it is classified now waits in the spool and is archived once somebody gives it exactly one `class:` tag, instead of being rejected and dropped after one look. `paperless_ingest_rejected_total` counts each such document once; alert on the new `paperless_ingest_oldest_pending_age_seconds` instead. The tap reads originals through the paperless API and checks them against paperless's recorded MD5, so `container_media_root` is gone and the tap needs no media volume. An unregistered `employment:` slug is refused, as an unregistered grant slug already was, rather than archived under a legal hold. ([#2](https://github.com/climate-resource/paperless-s3-archiver/pull/2))
- A `grant:<slug>` tag now raises the retain-until date of **any** class, instead of only
  being read by the `grant` clock.

  The rule it replaces asked a human to do arithmetic. A subcontractor invoice charged to a
  project is both a Buchungsbeleg and a record supporting a declared cost, it may carry only
  one class, and whoever filed it had to work out which of the two periods ran longer and
  pick that class. That is hostile on its own, and it is worse than it looks: `receipts` is
  the document's own year + N and grows every year while a grant's date is fixed, so which
  one wins changes over the life of a grant. Getting it wrong under-retains, permanently,
  in a store where a date can be extended and never shortened.

  So the grant tag is now a floor rather than an alternative. A document says what it is —
  `class:receipts` — and which grant it supports — `grant:futura` — and this computes the
  later of the two bases. Both appear in the explanation carried into the sidecar, so the
  reason a document outlives its own class is readable beside the date.

  Two behaviour changes follow, and both are why this is `breaking` rather than a feature:

  - A document on the `document_year` or `employment_end` clock that carries a grant tag may
    now get a **later** date than it did before. Nothing gets an earlier one — the floor only
    ever raises, which is the one combination that cannot be wrong.
  - A grant tag naming a slug the registry does not have is now a refusal on **every** class,
    not just on `eu-grant`. Previously a typo on a receipt silently lost the grant basis.
    Now it costs a re-tag, which is the trade the grant clock has always made.

  `class:eu-grant` is unchanged and still the right class for a document whose only basis is
  the agreement — a deliverable, a consortium agreement, a periodic report.

### Features

- Run outside docker compose: `--runtime external` checks that something else ran `document_exporter` recently enough instead of running it, `serve-metrics` serves the metrics files over HTTP for a scraper, and `tap --forget ID --reason TEXT` deliberately drops the job of a document withdrawn before it was classified. A job whose document the API does not show is kept and counted in `paperless_ingest_not_found`. ([#2](https://github.com/climate-resource/paperless-s3-archiver/pull/2))
- Initial release. Extracted from the `paperless` Ansible role in
  `climate-resource/infrastructure`, where it was a single 1551-line script with
  no tests, and split into modules with a suite covering the retention arithmetic,
  the export filter and the Object Lock behaviour.

  Three changes beyond the move: the config is validated on load rather than
  trusted; the two places that shell out to `docker` sit behind a `Runtime`
  interface so a second deployment shape is an implementation rather than a
  rewrite; and uploads no longer carry AWS-chunked framing or a trailing CRC32,
  which are an AWS wire format rather than an S3 API and are not accepted
  uniformly by S3-compatible stores.
