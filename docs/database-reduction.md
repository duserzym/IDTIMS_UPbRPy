# Reduce current upbdb ratios and publish dates

Use **File → Database…**. Enter the server's base URL (without `/v1`), lab UUID,
account UUID and an existing upbdb access token. The URL and IDs are saved in
the app's settings. The token stays in memory for this app session; it is never
written into a project or the outbox. This checkout previously supported only
offline database-linked CSVs, so it had no HTTP sign-in session to reuse.
`UPBDB_URL`, `UPBDB_LAB_ID`, `UPBDB_AUTHOR_ID`, and `UPBDB_TOKEN` supply the same
connection for unattended use. Do not put credentials in a link or a notebook.

Select **Sample**, **Chemistry batch** or **Fraction**, paste its UUID from
UPb Lab, and choose **Load ratios**. The app reads the paged fraction overview,
then loads current ratios and parent dates through bounded bulk detail reads and
verifies each current ratio's exact canonical row and SHA-256 before loading
the existing `idtims-fractions/1` input table. It lists absent ratios, Pb-only or
U-only rows, and missing database spike assignments with a reason. Duplicate
fraction labels across samples are refused together: open a sample or fraction
separately so the existing label-based input API cannot merge them. A current
ratio or parent date that is missing or no longer visible is listed explicitly
and excluded from reduction.

The picker and date preview show revision state captured at load: current and
latest ratios/dates separately, revision counts and creator display names.
Latest can be a newer draft while another revision remains current. A revision
that was approved earlier is labelled “previously approved”, not “draft”.
Current-date staleness and latest-date staleness are shown separately. Reload
to refresh these live display fields; they are excluded from revision hashes.

On **Tracer**, inspect and confirm the database spike. A database calibration
is kept in this document's registry snapshot; it does not replace the notebook
registry or another document's calibration. Identical installed calibrations
retain their historical decimal parsing. New calibrations use the database's
full-precision composition. The client independently hashes the exact canonical
registry source returned by upbdb (including its ASCII Unicode escapes), then
checks the composition and version against that source. A mismatched source
blocks loading or publication with a plain-word error. A legacy source marked
unavailable can still be loaded for calculation, but publication is refused:
ask the lab to re-import the original registry and reload verified inputs.
Existing setup, oxide and covariance checks still
apply. Choose diagnostic mode only deliberately; substitutions and warnings
accompany the published date. The numerical formulas are unchanged.

## Fraction setup and input sources

Database loading resolves **Spike Type** from the solution owning the pinned
spike version, using the database solution's `spike_type` (535 or 2535). This is
the calibration you confirm on Tracer. A measured row that supplies a different
type is an error; no type is inferred from its ratios or a local default. A
missing tracer name is also filled from that solution. The visible solution
catalog is paged once per load, and spike versions are fetched once per UUID,
including pinned inactive solutions. These rules apply only to database loading.

Filament's database rows already carry **Spike Weight (g)**. That weight, measured
ratios, tracer key/version and all other supplied row values stay pinned to the
ratio revision. **Sample Weight (mg)** is not held in the database: enter it in
the existing **Tracer** table, as with file-based inputs. The value and database
solution snapshot are saved with the project. If a required row input such as
spike weight is absent, correct the upstream ratio revision; the app does not
replace it with a sample mass or an inferred value.

For a 535 tracer, **Collector** must be F (Faraday) or D (Daly). Keep the measured
row's detector when present. If absent, enter it in the existing table: chemistry
metadata cannot identify the detector. A 2535 tracer does not require Collector,
but requires measured 202Pb/205Pb and its uncertainty from the ratio revision.
The U oxide value/formula come from the measured row when supplied; otherwise
enter the applicable value and formula in the existing table or explicitly
confirm that no oxide correction applies. No missing mass/detector is guessed.

Every nonempty effective table value is captured in the date revision's canonical
settings under `fraction_inputs`, with its value and source. **database** means
resolved from the pinned solution/connection; **row** means the immutable ratio
row (including database-linked spike weight); **user** means a supplementary
value for a field absent from that row. The same source-labelled values appear
in the preview. Settings also pin the database solution UUID/type, spike and
no-oxide confirmations. Changes to supplementary inputs require recalculation
and produce a new settings/revision hash. Measured-row edits remain prohibited.

Missing/invalid inputs are listed per fraction and per field. Headless reduction
returns `missing_inputs` and publishes **nothing** if any loaded fraction lacks
required inputs. GUI preview blocks publication until all included fractions
are complete; explicit Review exclusions are respected. Pb-only fractions are
listed as skipped and do not prevent complete fractions from being dated.
Database projects saved before solution snapshots were added must be reloaded
once to attach authoritative solution metadata before publishing.

After calculating and choosing included fractions in Review, return to
**File → Database… → Preview dates**. The preview shows the parent revision,
revision hash, warnings, substitutions, full result values, parent values and
numeric differences. **Publish drafts** creates immutable drafts and leaves
current pointers alone. **Publish and make current** additionally updates each
pointer with the parent and expected-current values captured when loaded.
The original measured row cannot be edited and then published under its old
ratio hash: reload it or publish a new measured-ratio revision in filament.

## Repeating an unchanged calculation

Publishing the same calculation again returns its existing date revision and
reports **“nothing changed”**. It creates no new date and moves no current pointer.
The comparison uses the ratio revision UUID and row hash, spike version UUID and
hash, constants hash, settings hash, engine version, diagnostic substitutions and
exact canonical results. A new parent, author, warning, display name or constants
version label alone does not create a scientifically different date.

Both the current and latest date are checked; current takes priority if both
match. An unchanged latest draft stays a draft, including when **Publish and make
current** was requested. Use UPb Lab's review to make that existing draft current.
A queue that already created its draft and was interrupted before its requested
pointer update still resumes that original operation with its idempotency key.

The preview includes `publication: "nothing changed"` and `existing_revision`
when its opened current/latest snapshots match. Publication refreshes the overview
and current/latest details in batches before any pending creates, so a match can
also be discovered after the preview or while an item was offline. Missing or
invisible date details stop publication rather than risk an unchecked duplicate.
The parent and expected-current baseline are retained for genuinely changed dates.

Headless publication outcomes return `state: "done"`, `nothing_changed: true`,
`message: "nothing changed"`, and the existing `revision`. The GUI shows the same
message and revision UUID. Existing finished outbox receipts are also reported
as unchanged when replayed. Local no-op receipts may be saved; dry-run still
creates neither receipts nor server writes. A Pb-only skip still gives the
existing nonzero headless exit status even if all complete fractions are unchanged.

A changed current date produces a review conflict. A date based on ratios that
are no longer current may be stored as a draft but cannot be made current.
Reload current ratios, calculate again and review the new preview. No conflict
is automatically forced or rebased. Partial batch publication is retained.

Publication is written locally before contacting the server. **Resume outbox**
retries interrupted work with the same revision hash and pointer idempotency key.
The default directory is `~/.local/share/idtims-reduction/outbox`; override it
with `IDTIMS_OUTBOX_DIR`. Entries are separated by server, lab and account and
contain previews, exact verified spike source and receipts, never access tokens.
Spike verification is repeated before replaying a queued create or promotion.
Older queue items without source proof or a fraction-input record are rejected; reload and preview again.
Already rejected receipts stay visible and require a newly reviewed revision
or removal of the old local receipt before re-enqueuing the same revision. Conflicts remain visible
and are not automatically retried. A lost pointer response uses the server's
seven-day idempotency window; after that, refresh and review any conflict.
Save an `.idtr` project to retain input, ratio, spike and parent snapshots for
offline calculation and publication after reconnecting. Loading a new selection
requires a server connection; there is no automatic background mirror.

## Deep links

UPb Lab may open `idtims://fraction/<uuid>`, `idtims://sample/<uuid>` or
`idtims://batch/<uuid>`. Each opens the database picker with that selection and
loads current measured ratios. Links cannot supply a server, account or token;
queries, fragments and unrelated targets are rejected. An existing app receives
links through its normal single-instance handoff or macOS file-open events.

The PyInstaller macOS bundle declares the scheme. Linux packaging includes
`packaging/idtims-reduction.desktop` (install as a desktop entry and register
`x-scheme-handler/idtims`). Windows packaging includes an explicit per-user
`packaging/register-idtims.ps1 -Executable <path>` registration script. Packaging
registration must be verified on installed builds; editing these files does not
register the source checkout with the operating system.

## Headless and notebook integration

No Qt, web browser or listening port is needed:

```sh
# Set UPBDB_* connection variables securely in your environment first.
.venv/bin/python -m idtims_app.database_cli --sample SAMPLE_UUID \
  --accept-database-spike --settings SETTINGS_JSON --fraction-inputs inputs.json --dry-run
.venv/bin/python -m idtims_app.database_cli --batch BATCH_UUID \
  --accept-database-spike --settings SETTINGS_JSON --fraction-inputs inputs.json --make-current
.venv/bin/python -m idtims_app.database_cli --retry-outbox
```

`idtims-database` is the equivalent installed console entry point. Dry-run
performs reads and calculations and prints the full publication preview, with
no server writes or outbox enqueue. Bulk detail POSTs are read-only requests. Omit `--make-current` to publish drafts.
`--confirm-no-oxide` explicitly confirms that no oxide correction applies to
rows without an oxide value. Settings retain their requested covariance mode;
the command never silently switches to diagnostic mode. Exit status is nonzero
for missing inputs, skipped/not-reduced fractions, conflicts, rejections or interrupted writes;
the JSON output includes per-fraction outcomes.

`--fraction-inputs` accepts a JSON filename or inline JSON. For example:

```json
{
  "defaults": {"Sample Weight (mg)": 0.01},
  "z2": {"Sample Weight (mg)": 0.02},
  "00000000-0000-0000-0000-000000000012": {"Sample Weight (mg)": 0.03}
}
```

These are synthetic values, not recommended sample masses. Precedence is
`defaults` < fraction name < fraction UUID. Defaults fill only gaps in the
measured row. Unknown or ambiguous targets, unsupported columns, and explicit
overrides of supplied row inputs are errors. Supplementary columns are
`Sample Weight (mg)`, `Collector`, `U Oxide 18O/16O` and `U Oxide Formula`.
Inputs naming a skipped Pb-only fraction are validated but never reduced.
Without sufficient values the command exits 1 with field-by-field `missing_inputs`
and creates no revisions or outbox items. A nonzero exit for a Pb-only skip can
still accompany successful publication of the complete fractions; inspect the
per-fraction JSON outcomes. Use `--confirm-no-oxide` only when that statement
applies to the loaded fractions.

```python
from idtims_app.database_cli import connection
from idtims_app.database import Outbox, reduce_and_publish

result = reduce_and_publish(
    connection(), sample_id="SAMPLE_UUID", accept_database_spike=True,
    dry_run=True, settings=my_existing_reduction_settings,
    fraction_inputs={"defaults": {"Sample Weight (mg)": 0.01}},  # synthetic example
)
```

Existing `read_fractions`, `load_grains`, `load_spike_data` and file-based
notebook workflows keep their signatures and defaults. The engine-level
`IDTIMS_UPbRPy.upbdb.Client` also supports canonical encoding, paged overviews,
ratio details, date list/details/creates, expected-current changes and resumable
uploads of exact bytes in chunks up to 8 MiB. Pass `session_created=callback` to
`upload` to durably retain a new upload ID before bytes are sent; resume with
`upload_id=...`. A transport can be injected for in-process tests.

## Contract and verification limits

The implemented server contract is `docs/tims-reduction-api.md` in the
read-only `upbdb-tims-reduction` worktree, including round 2 and its schemas.
`Client.ratio_details(ids)` and `Client.date_details(ids)` deduplicate and batch
at most 200 IDs, retain request order, and verify canonical texts/hashes. The
16 MiB response cap is honored: only deferred IDs are retried, missing IDs are
reported as exclusions, and individually oversized revisions use the documented
single-detail fallback. Defensive 413 responses split batches; invalid or
nonprogressing partitions stop with an error. Spike lookups are deduplicated
by version ID and each pinned source is tied to its content hash. Publication
uses resumable, idempotent per-revision creates as prescribed by the contract.

Spike source is hashed directly as exact UTF-8 bytes; it is never substituted
with a composition hash or re-encoded as `upbdb-json/1`. Stored and exactly
reconstructed sources are accepted. Unavailable original source requires a
registry re-import, preserving calibration identity and the existing hash.
Saved projects and outbox entries retain the source for offline verification.
The file `docs/contract-idtims-fractions-v1.md` is hash-pinned across applications
and must remain byte-identical; database integration notes belong here.

Synthetic in-process tests enforce row/settings/revision/spike hashes, pointer
checks, bulk limits/partial recovery, paging, draft idempotency, chunk offsets,
partial progress and offline replay. Qt tests exercise revision state, the
picker and publishing at 1024×640 and 1512×982. A supervisor should still check
deployed authentication/permissions, HTTP proxy behavior and OS cold/warm
deep-link delivery on packaged builds. No live server, browser, installer or
operating-system registration is exercised by these tests.
