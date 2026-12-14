# paperless-s3-archiver

Write [paperless-ngx](https://docs.paperless-ngx.com/) documents to a WORM object
store under Object Lock, with a statutory retention period computed for each
document from the class it belongs to.

Using this project, you can set up paperless-ngx as the index and the UI only.
It does not need to be the archive of record: that
is the bucket this program writes to. If paperless is lost, corrupted, or a
document is deleted from it, the record still exists, with a
server-side retain-until date that nobody — including the account owner holding
the master key — can shorten.

Built for a German *revisionssichere Dokumentenablage* (GoBD, § 147 AO), but
nothing here is Germany-specific: the retention table is configuration, and the
periods, their legal basis and the clock each one runs on come from the
deployment rather than from this code.

## What the object store has to support

Any S3-compatible store with Object Lock. It is developed against Backblaze B2
and tested against an AWS S3 emulation, and it names no provider anywhere in the
code. Six S3 calls are made — `put_object`, `head_object`, `get_object`,
`put_object_retention`, `list_objects_v2` and a managed download — so what your
store needs is:

- **Object Lock, enabled at bucket creation.** It cannot be retrofitted on any
  implementation, and on AWS S3 it also requires bucket versioning.
- **Per-object retention**, set on `PUT`. This program never sets a bucket
  default, so a mistake in one class cannot silently apply to everything.
- **`COMPLIANCE` mode**, if you want the guarantee that is the point of the
  exercise. `GOVERNANCE` is for the burn-in.
- **Legal holds**, if you use the `employment_end` clock. On B2 that needs the
  `writeFileLegalHolds` capability on the writer key.
- **Two credentials scoped to the one bucket**, one write-only and one
  read-only. Neither should be able to delete or to bypass governance.

Uploads are deliberately plain: AWS-chunked framing and trailing CRC32
checksums are turned off, because they are an AWS wire format rather than an S3
API and implementations differ on whether they accept the first and store the
second as object metadata. Integrity is established instead by a SHA-256 this
program computes, writes into the object's metadata and repeats in the sidecar
— verifiable by anyone holding the bytes, with no knowledge of this program.

Note this is not audited or certified in any way. It is your responsibility to
ensure that your use of this software meets your legal requirements, if you
decide to use it.

## The shape of it

```
upload ──▶ paperless-ngx (index, OCR, search, UI)      MUTABLE, restorable
               │
               │ post-consume hook writes a job file to the spool
               ▼
         paperless-archive tap  (holds the object-store keys)
               │
               ▼
         bucket, Object Lock                           ARCHIVE OF RECORD
```

The in-container hook holds no credentials, opens no network connection and
makes no retention decision; it records that a document was consumed and stops.
Everything that can write to the bucket runs outside paperless, so a flaw in the
application has no path to the archive.

## Install

```bash
uv tool install paperless-s3-archiver
```

Or run it without installing:

```bash
uvx paperless-s3-archiver --config /etc/paperless/crs/archive.json validate
```

A container image is published alongside each release:

```bash
docker run --rm ghcr.io/climate-resource/paperless-s3-archiver:latest --help
```

## Configure

One JSON file describes one legal entity. Everything that differs between
entities lives there, so a second entity is a configuration change rather than a
fork. Point at it with `--config` or `PAPERLESS_ARCHIVE_CONFIG`.

```json
{
  "entity": "example",
  "display_name": "Example GmbH",
  "hostname": "archive.example.com",
  "data_dir": "/data/paperless/example",
  "metrics_dir": "/var/lib/node_exporter/textfile",
  "container_export_root": "/usr/src/paperless/export",
  "api_base": "http://127.0.0.1:8101/api",
  "bucket": "example-archive",
  "endpoint": "https://s3.eu-central-003.backblazeb2.com",
  "region": "eu-central-003",
  "object_lock_mode": "GOVERNANCE",
  "burn_in_retain_days": 7,
  "correction_days": 7,
  "evidence_retain_years": 11,
  "export_retain_days": 90,
  "retention_classes": {
    "receipts": {
      "archive": true,
      "years": 9,
      "clock": "document_year",
      "basis": "§ 147 (1) Nr. 4, (3) AO — 8 years since BEG IV, + 1 margin"
    },
    "eu-grant": {
      "archive": true,
      "clock": "grant",
      "basis": "Grant agreement, typically N years after final payment"
    },
    "hr-file": {
      "archive": false,
      "clock": "none",
      "restricted": true,
      "basis": "No statutory retention basis. Art. 5 (1) (e), Art. 17 GDPR apply"
    }
  },
  "grants": {
    "futura": { "final_payment_year": 2030, "years": 5 }
  },
  "employments": {},
  "public_enabled": false,
  "public_until": ""
}
```

Credentials never appear in the config. They come from the environment:

| Variable | What it is |
| --- | --- |
| `PAPERLESS_ARCHIVE_WRITER_KEY_ID` / `_KEY` | Bucket-scoped key that may write and lock, but not delete |
| `PAPERLESS_ARCHIVE_READER_KEY_ID` / `_KEY` | Bucket-scoped key that may only read |
| `PAPERLESS_ARCHIVE_API_TOKEN` | Paperless DRF token for the archive jobs |

The two object-store roles are separate credentials, not one key used twice.
Neither holds `deleteFiles` or `bypassGovernance`.

## Retention classes

A document carries exactly one `class:<name>` tag. The class decides the
retain-until date **and whether the document is archived at all**. No class, or
two, is a refusal: the document stays in paperless until a human classifies it.

Each class names a `clock`, which is the year the period is measured from:

| `clock` | The period runs from | Also needs |
| --- | --- | --- |
| `document_year` | the document's own year | `years` |
| `grant` | the grant's final payment year | a `grant:<slug>` tag, and that slug in `grants` |
| `employment_end` | the year an employment ended | an `employment:<person>` tag, and that slug in `employments` |
| `none` | nothing; the class is never archived | — |

The retain-until date is always 31 December of `(clock year + years)`, never
"now plus N" — § 147 (4) AO starts the clock at the end of the calendar year of
the last entry.

A `grant:<slug>` tag is also a **floor** under every other clock. A subcontractor
invoice charged to a project is filed as `class:receipts` and tagged
`grant:futura`, and is held until the later of the two dates. Nobody has to work
out which period runs longer, and the sidecar's explanation names both bases. The
slug must be in `grants` whatever the class: an unknown slug is a refusal, so a
typo costs a re-tag rather than the grant period. `class:eu-grant` remains the
class for a document whose only basis is the agreement.

An `employment_end` document whose employment has not ended is archived under a
**legal hold**, with a floor retain-until computed from the document year. That
is what stops a contract signed in 2027 for an employment ending in 2045 from
unlocking in 2038. Setting `end_year` later replaces the hold with a real date.

`archive: false` means indexed and searchable but never written to the bucket,
which is what keeps material you may be obliged to erase under Art. 17 GDPR
erasable.

## Commands

```bash
paperless-archive validate      # check the config before it can write anything permanent
paperless-archive tap           # archive every document waiting in the spool
paperless-archive export        # export, filter and upload the nightly snapshot
paperless-archive inventory     # write a dated inventory of the bucket into the bucket
paperless-archive reconcile     # compare paperless against the bucket, both directions
paperless-archive metrics       # exposure, break-glass logins, liveness
paperless-archive serve-metrics # serve the metrics files on an HTTP scrape endpoint
paperless-archive tap --forget ID --reason TEXT  # drop a withdrawn document's job, on the record
paperless-archive fetch-export DIR    # download the latest export, for a restore drill
paperless-archive auditor-export DIR  # build a Z3 handover for one engagement
paperless-archive extend-retention    # move retain-until out where the config says longer
```

Every job writes Prometheus metrics to `metrics_dir` in node_exporter textfile
format, including on its failure path — a job that fails silently and a job that
never ran look identical to an alert rule otherwise. Every metric carries an
`entity` label, so a healthy instance cannot mask a broken one. Where no
node_exporter reads that directory, `serve-metrics` serves the same files over
HTTP.

### How long each artefact is locked

| Under | Locked for | Set by |
| --- | --- | --- |
| `documents/` | its class's period, from the document's own date | the class table |
| `exports/<date>/` | `export_retain_days` from upload | `export_retain_days` |
| `inventory/` and retention-extension records | `evidence_retain_years` | `evidence_retain_years` |

A nightly export is the way back to a working paperless, not the record: every
original is already locked on its own under `documents/`. Only recent exports
matter for a restore, and a copy kept every night for years would make the bucket
grow with the square of time. Object Lock stops deletion but does not delete, so
give the bucket a lifecycle rule that expires current and noncurrent versions
under `exports/` once `export_retain_days` have passed; the provider retries an
expiry until the lock allows it.

### Documents wait for their class

The post-consume hook fires when paperless has consumed a document, which is
usually before anyone has classified it. A document with no `class:` tag, or two,
therefore stays in the spool and is looked at again on every run, until somebody
files it. `paperless_ingest_pending_unclassified` and
`paperless_ingest_oldest_pending_age_seconds` say how many wait and for how long;
alert on the age, not on the count.

### A classification stands before it is locked

Under COMPLIANCE a wrong class or document date is permanent once written, so
`correction_days` gives people time to notice and fix one. A classified
document's job stays in the spool until its decision — the class, the `grant:`
and `employment:` tags and the document date — has stood unchanged for that many
days; any change restarts the window. A never-archived class waits too, so filing
something as personnel by mistake is as fixable as the reverse.
`paperless_ingest_holding` counts what waits.

`reconcile` reads the documents the tap last reported as held and does not count
them as gaps, for the window plus a day; past that a held document is a gap, so a
tap that never lets go is still noticed. The default of 0 archives on the first
run that sees exactly one class.

The tap reads the original through the API rather than from the path the hook
recorded, because paperless's filename format moves the file whenever its title
or correspondent changes, and checks it against the MD5 paperless recorded at
consumption before anything is locked.

A job whose document the API does not show stays too. A document withdrawn
before it was classified and a document this account was never granted look the
same from the API, and only the first may be dropped. Drop it with
`tap --forget <id> --reason "..."`, which journals the decision.

## Running it

| `--runtime` | Where | `document_exporter` is run by | The break-glass login is read by |
| --- | --- | --- | --- |
| `docker` | on the host of a docker compose project, with `compose_dir` | `docker compose exec` into the webserver container | `manage.py shell` in the webserver container |
| `external` | anywhere else, for example a Kubernetes Job | something else, before the export job runs; `export` only checks that `export_dir/full/manifest.json` is younger than `export_max_age_hours` | something else, before the metrics job runs; `metrics` reads `handoff/breakglass_last_login.json` under `data_dir` if it is under 15 minutes old |

On Kubernetes, the export Job runs `document_exporter` in an init container from
the paperless image, writing to the export volume, and `paperless-archive export`
in the main container. Neither container holds the other's credentials.

The metrics Job works the same way, because paperless's API does not serialise
`last_login`. An init container from the paperless image runs `manage.py shell`
and writes `{"username": ..., "last_login": <unix time or null>, "written_at": ...}`
to `handoff/breakglass_last_login.json`; `runtime.BREAKGLASS_QUERY` is the query.
When the login cannot be established, `metrics` leaves
`paperless_breakglass_last_login_timestamp_seconds` out and exits 1. It never reports 0,
which would read as "never logged in".

Jobs that overlap share `state.json` safely: each save merges its own changes
into the file under a lock instead of writing back the copy it loaded.

### Burn-in, then COMPLIANCE

`object_lock_mode` starts at `GOVERNANCE`. Everything written during burn-in is
**disposable**: objects carry a short retention, no legal holds are applied, and
`extend-retention --apply` refuses to run. Nothing counts as archived until it is
re-ingested under `COMPLIANCE` with real dates.

### When a period grows

A period can change after the objects were written — a grant extension moves the
final payment year, or the law changes, as BEG IV did to Buchungsbelege. Fix the
config first, then let the bucket catch up:

```bash
paperless-archive extend-retention                       # dry run, writes nothing
paperless-archive extend-retention --grant futura        # narrow it
paperless-archive extend-retention --apply --reason "FUTURA amendment 3: end moved to 2031"
```

It is declarative and safe to re-run: it recomputes every archived document's
date from the config, compares it with what the object carries, and only ever
moves a date **later**. Shortening is not offered and is never attempted. It
reads the sidecars rather than paperless, so it still works years later on a host
where the application no longer runs. Every applied run leaves a locked, dated
record in the bucket under `retention-extensions/`.

## Development

```bash
make virtual-environment   # uv sync + pre-commit install
make test                  # pytest
make checks                # ruff, ty, pylic, pre-commit
```

Changes go through a `changelog/<pr>.<type>.md` fragment; `towncrier` assembles
`CHANGELOG.md` at release time. A change to how a retain-until date is computed
is always `breaking`, however small the diff: dates written under the old rule
cannot be corrected downwards afterwards.

## Licence

Apache-2.0. See [LICENCE](LICENCE).
