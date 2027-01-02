"""The batch processing pipeline — engine work that turns inputs into outputs.

A batch that has reached ``created`` (all input files uploaded) is processed by
a **pipeline**: an ordered sequence of :class:`PipelineTask` steps sharing a
mutable :class:`PipelineContext`. Each task runs one :mod:`mf_ai_engine` processor
over the batch's input tables and contributes a :class:`Sheet` to the context;
:func:`run_pipeline` collects every sheet into a single workbook,
:data:`RESULTS_OUTPUT`. Today two tasks run — :class:`AnnotationTask` (*what*
each feature is) and :class:`AbundanceTask` (*how much* of it there is per sample
group) — keyed on ``Feature ID`` so their sheets line up row-for-row. A task
contributes one or more sheets (annotation one; abundance one per grouping
field). More tasks slot into :data:`DEFAULT_PIPELINE` without touching the route
or the background job.

The pipeline is storage-driven: it reads a batch's input files through the
:class:`~mf_ai_service.storage.BatchStorage`, runs the I/O-free engine over the
parsed records, and records sheets back onto the context. ``mf_ai_engine`` and
``openpyxl`` are imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from mf_ai_service.domain import DEFAULT_MEASURE, DEFAULT_STATISTIC
from mf_ai_service.storage import BatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from typing import TextIO

    from mf_ai_engine.processors.abundance import AbundanceProcessor
    from mf_ai_engine.processors.annotation import AnnotationProcessor

#: The processing output: one workbook with a sheet per task. Written under
#: ``<batch id>/<output filename>`` so it lists and downloads through the same
#: endpoints as the inputs.
RESULTS_OUTPUT = "massflowai.xlsx"

#: The annotations worksheet title. The abundance task instead titles each of its
#: tabs ``"abundances - <field>"`` for the grouping field it used (see
#: :func:`_abundance_sheet_title`), since it can emit several — one per field.
ANNOTATIONS_SHEET = "annotations"

# The input files the pipeline reads, each bound to a constant the tasks and their
# tests share. The two tasks read *different* feature tables: the annotation task
# reads the reformatted GNPS table (it carries the ion-identity-network fields),
# while the abundance task reads the full MZmine export (needed for any measure
# beyond `area` — height/mz/rt/detection_rate/…). So no feature table is shared
# between the tasks; each of the five required files is read by exactly one task.
# The filenames follow the batch-wide naming convention documented on
# :data:`~mf_ai_service.domain.REQUIRED_BATCH_FILES`.
_ANNOTATIONS_FILE = "annotations.csv"
_GNPS_FEATURE_TABLE_FILE = "gnps_feature_table_reformated.csv"
_GNPS_LIBRARY_FILE = "gnps_merged_results.tsv"
_MZMINE_FEATURE_TABLE_FILE = "mzmine_full_feature_table.csv"
_METADATA_FILE = "metadata.csv"

# The Excel worksheet-name rules openpyxl enforces, applied by
# _abundance_sheet_title: a 31-char limit (the "abundances - " prefix counts
# toward it) and a set of forbidden characters. Excel's own edge-apostrophe and
# reserved-name ("History") rules are handled there too — the prefix neutralises
# most of them (see that function).
_SHEET_TITLE_MAX = 31
_SHEET_TITLE_FORBIDDEN = re.compile(r"[:\\/?*\[\]]")


def _read_table(
    stream: TextIO, *, name: str, delimiter: str = ","
) -> list[dict[str, Any]]:
    """Parse a CSV/TSV text ``stream`` into records (one dict per row).

    ``stream`` is a UTF-8 text stream (see
    :meth:`~mf_ai_service.storage.BatchStorage.open_input`), consumed incrementally
    so a large input is never held whole in memory as one decoded string. ``name``
    is the file's name (used only in the error messages below).

    A file in a non-UTF-8 encoding raises a :class:`UnicodeDecodeError` as the
    stream is decoded during iteration; it is caught and re-raised as a clear,
    file-naming :class:`ValueError`, so the batch's error_message tells the caller
    which file to re-export and why rather than leaking the raw error.

    A duplicate column header is rejected with a clear, file-naming
    :class:`ValueError`: ``csv.DictReader`` would otherwise silently keep only the
    last column of a repeated name (collapsing ``id,…,id``), turning a malformed
    export into wrong data. A **ragged** row — one whose field count does not
    match the header — is rejected the same way (``DictReader`` pads a short row
    with ``None`` and buckets a long row's surplus under a ``None`` key); a
    legitimately empty cell is ``""`` (not ``None``), so this never trips on blank
    values.
    """
    reader = csv.DictReader(stream, delimiter=delimiter)
    rows: list[dict[str, Any]] = []
    try:
        # fieldnames reads the header row; it is None only for an empty file (no
        # header), which has no columns — so neither guard below has to run.
        fieldnames = reader.fieldnames
        if fieldnames is not None:
            # Count in one pass (Counter), not a per-header .count() scan, which
            # would be O(columns^2) — feature tables can run to many columns.
            duplicates = sorted(
                h for h, n in Counter(fieldnames).items() if n > 1
            )
            if duplicates:
                raise ValueError(
                    f"{name} has duplicate column headers: "
                    f"{', '.join(duplicates)}. "
                    "Re-export it with unique column names."
                )
        for row in reader:
            # A field-count mismatch lands a long row's surplus cells under a None
            # key (restkey) or leaves a short row's missing value None (restval);
            # either means the row doesn't line up with the header, so reject it —
            # naming the file and line — rather than passing it on misaligned.
            if None in row or None in row.values():
                raise ValueError(
                    f"{name} has a malformed row at line {reader.line_num}: "
                    f"its column count does not match the "
                    f"{len(fieldnames or ())} header columns. Re-export it so "
                    "every row has one value per column."
                )
            rows.append(dict(row))
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{name} is not valid UTF-8; re-export it as UTF-8."
        ) from exc
    return rows


@dataclass
class Sheet:
    """One worksheet of the results workbook — a titled, column-ordered table.

    ``columns`` fixes the header and order so the sheet's schema is stable even
    when a record omits a key (written blank) or carries an extra one (ignored),
    mirroring ``csv.DictWriter(extrasaction="ignore")``.
    """

    title: str
    columns: list[str]
    rows: list[dict[str, Any]]


def _write_workbook(sheets: list[Sheet]) -> io.BytesIO:
    """Serialise ``sheets`` into one ``.xlsx`` workbook, returned as a rewound
    :class:`io.BytesIO` ready to stream to storage.

    A sheet with rows becomes a worksheet titled ``sheet.title`` with
    ``sheet.columns`` as the header row; a cell missing from a record is left
    blank and an extra key is dropped, so each tab's columns are exactly
    ``sheet.columns``.

    A sheet with no rows is written as a completely empty tab — not even the
    header row — so an empty result (the abundance processor finding nothing,
    say) reads at a glance as "no data" rather than a lone header whose body went
    missing.

    ``sheets`` must be non-empty: a workbook needs at least one worksheet, and an
    empty run is a programming error (an empty :data:`DEFAULT_PIPELINE`), so it
    is rejected with a clear :class:`ValueError` rather than openpyxl's opaque
    "At least one sheet must be visible" on save.

    Uses openpyxl's **write-only** mode, which streams each row into the workbook
    zip without keeping a ``Cell`` object per cell alive — so a large result
    serialises in a bounded footprint rather than materialising every cell. The
    workbook is saved into a ``BytesIO`` that is rewound and returned (not
    ``getvalue()``-d to ``bytes``), so the serialised payload exists once and the
    caller streams it straight out.
    """
    if not sheets:
        raise ValueError(
            "cannot write a workbook with no sheets; the pipeline produced none."
        )

    from openpyxl import Workbook

    # write_only=True starts with no sheets (the default mode starts with one
    # active sheet), so each tab is added explicitly, in order.
    workbook = Workbook(write_only=True)
    for sheet in sheets:
        worksheet = workbook.create_sheet(title=sheet.title)
        # Leave a row-less tab completely empty — no header row either.
        if not sheet.rows:
            continue
        worksheet.append(sheet.columns)
        for record in sheet.rows:
            worksheet.append([record.get(column) for column in sheet.columns])
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


@dataclass
class PipelineContext:
    """State threaded through a pipeline run.

    ``batch_id`` scopes every storage access to the batch's folder.
    ``annotation_processor`` and ``abundance_processor`` are the engine
    processors the tasks run. ``statistic``, ``measure`` and ``fields`` are the
    batch's chosen abundance config, read by :class:`AbundanceTask` (per-batch
    rather than module constants); ``fields=None`` lets the engine choose the
    grouping column(s). ``sheets`` collects the worksheets each task produces, in
    run order; :func:`run_pipeline` writes them into one workbook once every task
    has finished, so a failure part-way writes nothing.

    Tasks read their input tables through :meth:`read_table` (which caches each
    parsed file for the run); :func:`run_pipeline` calls :meth:`clear_tables`
    between tasks. See those methods for the caching and its memory rationale.
    """

    batch_id: str
    storage: BatchStorage
    annotation_processor: AnnotationProcessor
    abundance_processor: AbundanceProcessor
    # The batch's abundance config, carried per-run (per-batch). Defaulted so a
    # direct constructor call need not pass them; run_pipeline always sets them.
    statistic: str = DEFAULT_STATISTIC
    measure: str = DEFAULT_MEASURE
    fields: tuple[str, ...] | None = None
    sheets: list[Sheet] = field(default_factory=list)
    # Parsed-input cache keyed by (filename, delimiter); filled by read_table,
    # emptied between tasks by clear_tables. Safe because a run's inputs are
    # immutable while it executes (the batch is `processing`; uploads happen only
    # during `creating`). repr=False: the tables are large.
    _tables: dict[tuple[str, str], list[dict[str, Any]]] = field(
        default_factory=dict, repr=False
    )

    def read_table(
        self, filename: str, *, delimiter: str = ","
    ) -> list[dict[str, Any]]:
        """Open, stream and parse one input file, caching the result for the run.

        Returns the file's rows (one dict per row). The first call for a given
        ``(filename, delimiter)`` opens the file as a text stream and parses it
        incrementally (see
        :meth:`~mf_ai_service.storage.BatchStorage.open_input` and
        :func:`_read_table`), so a large input is never held both as raw bytes and
        as a decoded string at once; later calls within the same task return the
        cached records without re-opening (:meth:`clear_tables` empties the cache
        between tasks).

        The *decoding* is incremental, but the parsed rows are materialised in
        full: the returned list — and the engine call it feeds — holds every row of
        the file for the task's duration, so peak memory is O(rows) per task
        (bounded by the largest single task's inputs, which :meth:`clear_tables`
        frees between tasks, rather than by any streaming here). A task over a table
        too large for that would window or chunk here instead of returning one list.
        """
        key = (filename, delimiter)
        if key not in self._tables:
            with self.storage.open_input(self.batch_id, filename) as stream:
                self._tables[key] = _read_table(
                    stream, name=filename, delimiter=delimiter
                )
        return self._tables[key]

    def clear_tables(self) -> None:
        """Drop the cached parsed inputs, freeing their memory.

        Called between tasks by :func:`run_pipeline`: no input is shared across
        tasks today, so a task's parsed tables can be released as soon as it
        finishes rather than kept alive for the whole run (which would hold every
        task's inputs — the large feature tables — in memory at once). Within a
        task the cache still prevents re-reading the same file twice.
        """
        self._tables.clear()


class PipelineTask(Protocol):
    """One step of the processing pipeline."""

    def run(self, ctx: PipelineContext) -> None:
        """Do the step's work, reading from and recording onto ``ctx``."""


class AnnotationTask:
    """Run the annotation processor over a batch's inputs into an annotations sheet.

    Reads the three input tables the processor needs from storage, runs the
    I/O-free ``AnnotationProcessor``, and appends the annotation table as the
    :data:`ANNOTATIONS_SHEET` sheet (:func:`run_pipeline` writes it).
    """

    def run(self, ctx: PipelineContext) -> None:
        # ANNOTATION_COLUMNS is re-exported at the package level; the processor
        # and its input live in the ``annotation`` submodule.
        from mf_ai_engine.processors import ANNOTATION_COLUMNS
        from mf_ai_engine.processors.annotation import AnnotationInput

        annotation_input = AnnotationInput(
            annotations=ctx.read_table(_ANNOTATIONS_FILE),
            feature_table=ctx.read_table(_GNPS_FEATURE_TABLE_FILE),
            library=ctx.read_table(_GNPS_LIBRARY_FILE, delimiter="\t"),
        )
        result = ctx.annotation_processor.process(annotation_input)
        ctx.sheets.append(
            Sheet(
                title=ANNOTATIONS_SHEET,
                columns=list(ANNOTATION_COLUMNS),
                rows=result.annotations,
            )
        )


#: Prefix on every abundance worksheet title (``"abundances - <field>"``). Counts
#: toward Excel's 31-char limit, so the normalised field gets the remaining
#: ``_SHEET_TITLE_MAX - len(prefix)`` characters.
_ABUNDANCE_TITLE_PREFIX = "abundances - "


def _abundance_sheet_title(field_name: str, used: set[str]) -> str:
    """An Excel-safe, unique ``"abundances - <field>"`` worksheet title.

    Normalises ``field_name`` to Excel's sheet-name rules (see the inline steps),
    prefixes it, truncates to the 31-char limit, and de-duplicates against ``used``
    with a numeric suffix (adding the result to ``used``). A field that normalises
    to nothing falls back to bare ``"abundances"``.

    The prefix earns two of Excel's whole-name rules for free: a title starting
    with ``a`` can neither begin with an apostrophe nor equal the reserved
    ``"History"``, so only a *trailing* apostrophe needs stripping and ``"History"``
    needs no special-casing.
    """
    # Fit the field into the room the prefix leaves within the 31-char limit.
    # (Named `cleaned`, not `field`, to avoid shadowing the dataclasses.field import.)
    budget = _SHEET_TITLE_MAX - len(_ABUNDANCE_TITLE_PREFIX)
    cleaned = _SHEET_TITLE_FORBIDDEN.sub("_", field_name).strip()
    # Strip edge apostrophes/whitespace, truncate to the budget, then strip again:
    # the cut can expose an apostrophe that was internal, and the title (prefix +
    # cleaned field) must not end with one.
    cleaned = cleaned.strip("'").strip()[:budget].rstrip("'").rstrip()
    base = f"{_ABUNDANCE_TITLE_PREFIX}{cleaned}" if cleaned else "abundances"
    title = base
    suffix = 2
    while title in used:
        tag = f"_{suffix}"
        title = f"{base[: _SHEET_TITLE_MAX - len(tag)]}{tag}"
        suffix += 1
    used.add(title)
    return title


class AbundanceTask:
    """Run the abundance processor over a batch's inputs into abundance sheets.

    Reads the **full MZmine feature table** (needed for any measure beyond
    ``area``) and the sample metadata, then runs the I/O-free ``AbundanceProcessor``
    via :meth:`process_fields`, which collapses the per-sample intensity columns
    into one value per sample group **for each grouping field** and returns
    ``{field: AbundanceResult}``. Each result becomes its own sheet, titled
    ``"abundances - <field>"`` (see :func:`_abundance_sheet_title`). The processor
    keys on ``Feature ID``
    with the same rule as the annotation task, so every abundance sheet lines up
    one-to-one with the annotations sheet. Each sheet's columns are data-driven
    (``Feature ID`` plus the sample groups present), from
    :attr:`AbundanceResult.sample_types`.

    The ``statistic``, ``measure`` and grouping ``fields`` are **per-batch**: they
    come off the :class:`PipelineContext` (the batch's own config), not module
    constants, so a batch is aggregated and grouped however it was created without a
    code change. ``fields=None`` lets the engine choose the grouping column(s) (see
    :class:`~mf_ai_service.domain.Batch`). The engine validates ``measure`` and the
    grouping column(s) and raises a clear error if a value can't be satisfied.
    """

    def run(self, ctx: PipelineContext) -> None:
        from mf_ai_engine.processors.abundance import AbundanceInput

        abundance_input = AbundanceInput(
            feature_table=ctx.read_table(_MZMINE_FEATURE_TABLE_FILE),
            metadata=ctx.read_table(_METADATA_FILE),
            # Carried as plain strings (from the batch's stored/JSON config), but
            # the engine types statistic/measure as Literal unions and validates
            # the value at runtime — so cast past the stricter static type here.
            statistic=cast(Any, ctx.statistic),
            measure=cast(Any, ctx.measure),
        )
        # None → let the engine choose; otherwise a list of the batch's columns.
        fields = None if ctx.fields is None else list(ctx.fields)
        results = ctx.abundance_processor.process_fields(abundance_input, fields)
        # Seed the used-title set with the sheets already produced (the annotations
        # tab) so a field named like an existing tab can't collide with it.
        used = {sheet.title for sheet in ctx.sheets}
        for field_name, result in results.items():
            ctx.sheets.append(
                Sheet(
                    title=_abundance_sheet_title(field_name, used),
                    columns=["Feature ID", *result.sample_types],
                    rows=result.abundances,
                )
            )


#: The pipeline, in run order (and sheet/tab order in the workbook). Appending a
#: task here adds a tab without changing the route or the background job.
DEFAULT_PIPELINE: tuple[PipelineTask, ...] = (AnnotationTask(), AbundanceTask())


def run_pipeline(
    batch_id: str,
    storage: BatchStorage,
    annotation_processor: AnnotationProcessor,
    abundance_processor: AbundanceProcessor,
    *,
    statistic: str = DEFAULT_STATISTIC,
    measure: str = DEFAULT_MEASURE,
    fields: tuple[str, ...] | None = None,
    pipeline: tuple[PipelineTask, ...] = DEFAULT_PIPELINE,
) -> dict[str, io.BytesIO]:
    """Run every task over ``batch_id`` and return the files produced.

    Tasks run in order against one shared context, each appending one or more
    sheets; the collected sheets are written into one workbook
    (:data:`RESULTS_OUTPUT`) and returned as ``{name: rewound BytesIO}`` — a
    stream the caller hands to
    :meth:`~mf_ai_service.storage.BatchStorage.upload_stream`. It is not uploaded
    here, so the caller controls when it is written and nothing is produced if a
    task raises part-way through. The parsed-input cache is cleared between tasks
    so each task's tables are freed rather than all held at once.

    ``statistic``, ``measure`` and ``fields`` are the batch's abundance config (see
    :class:`AbundanceTask`); they default to
    :data:`~mf_ai_service.domain.DEFAULT_STATISTIC`,
    :data:`~mf_ai_service.domain.DEFAULT_MEASURE` and ``None`` (engine-chosen grouping)
    so a caller that doesn't set them (a test, say) gets the documented defaults,
    while the ``/process`` route passes the batch's own values.
    """
    ctx = PipelineContext(
        batch_id=batch_id,
        storage=storage,
        annotation_processor=annotation_processor,
        abundance_processor=abundance_processor,
        statistic=statistic,
        measure=measure,
        fields=fields,
    )
    for task in pipeline:
        task.run(ctx)
        # Free this task's parsed inputs before the next (see clear_tables).
        ctx.clear_tables()
    return {RESULTS_OUTPUT: _write_workbook(ctx.sheets)}


__all__ = [
    "RESULTS_OUTPUT",
    "ANNOTATIONS_SHEET",
    "Sheet",
    "PipelineContext",
    "PipelineTask",
    "AnnotationTask",
    "AbundanceTask",
    "DEFAULT_PIPELINE",
    "run_pipeline",
]
