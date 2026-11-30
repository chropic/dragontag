# Engineering invariants

These contracts protect audio files, database truth, and user-visible state.
Each section points to canonical code and representative regression tests. Read
the implementation before changing it; the tests demonstrate edge conditions
more precisely than prose can.

## Physical files and auditability

**Mutate atomically and lock the whole operation.** Any in-place audio change
uses `tagging/writers/_atomic.py::atomic_inplace`, which works on a temporary
copy and replaces the original only after a successful save. The caller holds
`library/filelock.py::path_lock` across the complete read-modify-write or move
sequence. Do not put the lock inside `atomic_inplace`: existing callers already
hold the non-reentrant per-path lock. See `test_atomic_writes.py` and
`test_filelock.py`.

**Treat movement as a returned result, not an exception contract.**
`library/mover.py::move` returns `MoveResult(moved, destination, conflict)` and
can report a destination conflict without raising. Every caller must inspect
the result. Move a neighboring `.lrc` through `move_lyric_sidecar`. If disk
movement succeeds but a database update fails, attempt and verify compensation;
if compensation fails, report `DIVERGED` and the true path. See
`test_mover_verify.py`, `test_revert_move_back.py`, and
`test_bug_sweep_rollbacks.py`.

Non-overwrite movement must publish without replacing a destination created
concurrently. Cross-filesystem movement copies to a destination-side temporary
file, verifies it before publication, and retains the source until publication
succeeds. A link or rename can return `EXDEV` across Linux bind mounts even
when both paths report the same device ID; fall back to a staged copy. A failed
copy or publish must never destroy the only source, and a replacement file at
the source path must not be unlinked as cleanup.

**Resolve destination directories through one choke point.** Use
`library/paths.py::build_destination(..., ensure_dirs=True)` for canonical
library directories. It holds a global resolve-and-create lock so concurrent
files converge on one case/punctuation variant. Failure to scan an existing
parent raises `DestinationUnresolved`; callers must route to review or skip,
never create a possible case twin. See `test_destination_race.py`.

**Keep destructive writes auditable.** A full tag rewrite captures a snapshot
first and records `FileChange`, including branches where tagging succeeded but
movement did not. If a later conflict resolution changes the final location,
repoint the audit row. Pass the pre-move path to `pipeline._upsert_track` so a
move cannot leave a phantom index row. See `test_bug_sweep_apply_paths.py`,
`test_bug_sweep_repo.py`, and `test_bug_sweep_library_integrity.py`.

`tagging.snapshot.capture` distinguishes a readable empty tag set from a failed
read. A failed snapshot aborts a full rewrite before any audio mutation; an
empty snapshot is valid and remains revertable.

Cleanup never deletes audio. `library.actions.cleanup_library` defaults to
report-only and quarantines eligible leftovers under the configured quarantine
root when applied. Prune deletes only recognized junk; it quarantines other
non-audio files only from folders with no audio, then removes empty folders.
Its quarantine must remain excluded from walks and scans. Audio-bearing orphan
discs stay in place. Protected tracks are not moved. See
`test_cleanup_library.py` and `test_cleanup_artist_twins.py`.

**Health-page fixes are issue- and page-scoped.** Page forms submit the visible
track IDs; recheck each ID against the live issue before queueing so report
changes cannot pull new tracks onto a submitted page. Validate row-action IDs
against the issue and current page. Do not substitute a folder-wide helper for
a page fix: lyrics, covers, genres, and retagging are separate operations, and
each helper must recheck its own missing-field condition and track protection
under the path lock. "Fetch all" selects current missing lyrics/cover/genre
findings across pages on the server, then uses the same missing-only worker and
protection checks. Remove a snapshot finding only after verifying its issue is
resolved on disk; a newly written album sidecar can resolve findings for that
directory, while embedded art resolves only that track. Release-group cover
fallback remains gated by the explicit user setting. Duplicate deletion is a
separate, explicit permanent action; it must revalidate the confirmed path,
duplicate membership, and protection under the path lock. A group ignore
changes only persistent report state, not files or index rows.

Incomplete-album snapshots compare release/medium/track slots, not file counts
or recording IDs alone. Only a fresh, complete MusicBrainz inventory and an
unambiguous indexed slot can be reported missing; duplicate, conflicting,
unnumbered, unavailable, or incomplete evidence is uncertain. Legacy and stale
rows are display-only, and a failed refresh preserves the last good snapshot.
See `test_incomplete_album.py`.

**A library scan must prove the mount is readable before pruning rows.**
Unavailable roots and traversal errors fail the scan; an empty scan with indexed
tracks or a suspicious near-total disappearance leaves those rows and job links
untouched. Intentional library emptying must use explicit library management.
See `test_scanner_prune.py`.

The Settings index rebuild is index-only: it never mutates library audio, keeps
track IDs, protection, and existing job links for unchanged paths. It clears
affected health findings and marks incomplete-album snapshots stale. It
validates every configured root and requires a readable audio header for each
candidate, including untagged files. Unreadable roots or headers, changed
inventories, suspicious mass disappearance, or concurrent index changes abort
without pruning. It does not replace the database or erase job, review,
schedule, or audit history.

## Tags and identification

**One conceptual schema spans every supported format.** `tagging/schema.py`
defines `TrackTags`; full writes dispatch through `tagging/writers/__init__.py`
to FLAC, MP3, WAV, and MP4. A new field is incomplete until every applicable
writer and normalized read path agree. Multi-value metadata stays as native
multiple values, not one separator-joined string. See `test_schema_vorbis.py`,
`test_writers_multivalue.py`, and `test_existing_tags_mbid_readback.py`.

Track and disc totals of zero mean unknown and are omitted. Partial MP4 edits
must preserve the untouched half of `trkn` and `disk` tuples. Clearing a field
must remove its frame or atom rather than write a blank that later reappears.
See `test_partial_clear_and_mp4_totals.py` and
`test_album_link_mp4_totals.py`.

**Normalize every apply path.** Candidate, manual, bulk, and in-library apply
flows call `pipeline.prepare_tags` before a full write so mandatory release
type/status defaults and formatting remain consistent. A rewrite that does not
refetch lyrics or advisory data must carry existing values across the canonical
clear. See `test_bug_sweep_apply_paths.py` and `test_routes_review_actions.py`.

MusicBrainz payloads are untrusted dictionaries: explicit nulls, mixed
artist-credit elements, and missing nested keys are normal. Mirror established
helpers instead of indexing nested structures directly. Album-level fields
such as media and totals must be normalized release-wide, and grouped source
folders must retain album-level election instead of selecting each edition in
isolation. See `test_musicbrainz_credits.py`, `test_infer_release_type.py`, and
`test_album_election.py`.

Candidate JSON has one authoritative normalized shape. Automatic lookup,
AcoustID, direct recording/release MBID expansion, manual search, persistence,
reload, and bulk apply preserve title, artist, and album independently. Review
artwork follows the selected tagging release unless an alternate thumbnail was
explicitly selected; a stale hidden default is never an alternate choice. See
`test_musicbrainz.py` and `test_review_queue_integrity.py`.

## Pipeline, tasks, and database state

**All automatic identification reaches the common gates.** New clue or lookup
paths converge on `pipeline._finalize_and_commit`; otherwise dry-run and review
policy can be bypassed. `pipeline._commit_tag_path` checks
`library.duplicates.find_duplicate_tracks` before artwork/lyrics requests and
before any mutation. Duplicate lookup is scoped to the chosen destination
library and excludes the same physical file during in-library retagging. See
`test_pipeline_dry_run_shortcircuit.py` and `test_ingest_duplicates.py`.

`pipeline.enqueue` deduplicates against pending work. Callers explicitly
re-tagging a file already in review use the established `requeue_reviews`
behavior rather than creating a second active job. Use
`models.ACTIVE_JOB_STATUSES` for running-work guards and the model enums for
state/reason values. See `test_pipeline_guard.py`.

Committed ingest rows are the durable work queue; `pipeline.submit` only wakes
the single feeder. Bulk re-tags commit each source directory as one transaction
so release election cannot see a partially queued album. Recover interrupted
automatic work before starting the feeder, and
never resume `manual_selection` rows unattended after restart. See
`test_ingest_feeder.py`.

**Do not hold SQLite write transactions across network calls.** Commit any
clue/log state before MusicBrainz, AcoustID, artwork, lyrics, or webhook work.
SQLite has one writer; a flushed but uncommitted session can block enqueueing
and UI requests for the entire network timeout.

Long work uses `tasks.run_task` or `run_chain` and reports through `TaskCtx`.
Keep `_live_threads` registration and cancellation events valid until a worker
actually finishes. The stale-job reaper must spare a live thread even when a
long operation has not emitted a recent heartbeat. See `test_tasks_reaper.py`
and `test_tasks_chain.py`.

Opt-in album completion must refresh the exact MusicBrainz release-slot
inventory, reject ambiguous or low-quality slskd sources, and preserve the
download mount as read-only. Copy validated audio into dedicated staging and
enqueue it with the exact release-track ID through the normal pinned ingest
gates; never move or delete the source download. See
`test_album_completion.py` and `test_incomplete_album.py`.

All persisted datetimes are naive UTC from `timeutil.now_utc`. Convert only at
display boundaries through `main._local_tz`; `scheduler._cron_tz` follows the
same timezone precedence before converting the next fire back to naive UTC.
See `test_timezone_resolution.py` and `test_bug_sweep_core.py`.

## Review and MusicBrainz contribution safety

Manual review text is normalized and autosaved to `ReviewDraft` through an
authenticated POST. Drafts are removed only when a job is successfully
resolved, skipped, explicitly reset, cleared, or found stale at startup.
Browser storage owns UI-only choices, never uploaded cover bytes, and DOM
absence is not evidence that state is stale. Checkbox/title targets remain
independent. See `test_review_drafts.py`, `test_review_queue_integrity.py`, and
the optional `test_browser_queue_smoke.py`.

MusicBrainz WS/2 is used only for search and verification. Core entity creation
uses the official seeded web editors and the user's existing MusicBrainz browser
session; dragontag stores no passwords, cookies, OAuth tokens, or API
credentials. Every plausible duplicate requires an explicit
reuse/new/different-edition decision before handoff. Returned MBIDs mean only
submitted/available, not accepted.

Duplicate preflight, entity refresh, and confirmed local apply run as tracked,
cancellable tasks. Network calls happen outside SQLite write transactions and
outside `path_lock`. A failed, ambiguous, pending, or cancelled refresh never
writes tags, moves a file, or resolves its review job. Handoff, submitted,
verified, and applied outcomes remain auditable after ordinary job cleanup. See
`test_musicbrainz_contributions.py` and `test_musicbrainz_responsiveness.py`.

MusicBrainz clients share a one-request-start-per-second gate. The mutex guards
only the next start time and is released before the network response, so a slow
ingest lookup cannot serialize unrelated interactive searches behind its full
response duration.

## Configuration and web boundaries

`config._Store` writes `settings.json` atomically and serializes read-modify-
write with `transact`. Pipeline-critical settings need save-time validation so
invalid templates or timeouts cannot poison every later job. A user-editable
setting changes four surfaces: `UserSettings`, the settings form,
`main.settings_update`, and the consumer. See `test_config_atomic.py`,
`test_config_validators.py`, and `test_routes_sweep_guards.py`.

Authenticated routes take `Depends(require_auth)`. Mutations use POST;
destructive forms require confirmation. Optional checkboxes must tolerate the
browser omitting them. Long work returns promptly after queueing a tracked job
rather than polling or sleeping in a request handler.

Jinja autoescape covers HTML contexts, not URLs; apply `urlencode` to user
values in query strings. Hand-built `HTMLResponse` content must use
`html.escape`. HTMX endpoints retain a correct plain-form fallback and must
respect response/swap semantics already exercised by route tests. Form-
associated controls may live outside their form, and nested HTMX controls must
not accidentally inherit an ancestor request's parameters. See
`test_routes_review_actions.py`, `test_review_queue_integrity.py`, and
`test_bug_sweep_repo.py`.

Uploads are streamed in bounded chunks and partial files are removed on error.
Remote URLs and payload sizes use the shared network validation/cap helpers;
cover images go through the established decode-bomb and MIME normalization
paths. See `test_routes_upload_retag.py`, `test_net_ssrf.py`, and
`test_decompression_bomb_guard.py`.

All web assets are vendored. Do not introduce CDN requests. Follow
[the frontend guide](../frontend/README.md) for visual and build contracts.
