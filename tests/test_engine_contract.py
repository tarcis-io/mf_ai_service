"""Contract test: run the pipeline over the REAL mf_ai_engine processors.

The default suite runs the pipeline against *fake* engine processors (see
``_fakes``), so it exercises the service's own code but never the real
``AnnotationProcessor`` / ``AbundanceProcessor`` API the pipeline depends on — a
future engine bump that renamed ``process_fields`` or reshaped ``AbundanceResult``
would keep the whole suite green and break only in production. ``pyproject.toml``
flags this coupling: a pin bump "must land on a commit that still exposes what this
service reads".

This closes that gap. It builds the real processors through the service's own seam
(:func:`~mf_ai_service.core.engine.get_annotation_processor` /
``get_abundance_processor``) and runs the real :func:`run_pipeline` over minimal but
valid input tables, asserting the workbook comes out with the annotations tab keyed
on the engine's *own* ``ANNOTATION_COLUMNS`` and one ``abundances - <field>`` tab —
so an incompatible engine change fails here rather than in production.

It is **opt-in**: the module is skipped unless ``RUN_ENGINE_CONTRACT`` is set, so the
default cloud-free suite and its 100% coverage gate are unaffected. ``mf_ai_engine``
is a hard dependency and always importable, but running the real engine pins this to
whatever engine commit is installed, so it belongs with a pin bump, not every run
(the same opt-in shape as the Firestore-emulator suite). Run it with::

    RUN_ENGINE_CONTRACT=1 pytest --no-cov tests/test_engine_contract.py

or ``make test-contract`` (which sets the flag and turns coverage off). CI runs it as
its own step (see ``.github/workflows/check.yml``).
"""

from __future__ import annotations

import os

import pytest
from openpyxl import load_workbook

from mf_ai_service.processing import ANNOTATIONS_SHEET, RESULTS_OUTPUT, run_pipeline
from mf_ai_service.storage.memory import InMemoryBatchStorage

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_ENGINE_CONTRACT"),
    reason="engine contract test is opt-in (set RUN_ENGINE_CONTRACT to enable)",
)

# The abundance tab title for the auto-selected ATTRIBUTE_Sample_Type grouping column:
# "abundances - " + "ATTRIBUTE_Sample_Type", truncated to Excel's 31-char sheet-name
# limit (the prefix counts) — the same title the faked pipeline tests assert.
_ABUNDANCE_TAB = "abundances - ATTRIBUTE_Sample_T"

# Minimal valid input tables shaped to the engine's real column conventions: one
# feature ("1") annotated by both the MZmine (annotations.csv, id column) and GNPS
# (gnps_merged_results.tsv, #Scan# column) sources, a reformatted feature table
# (row ID), and a full-MZmine feature table whose per-sample areas use the
# "datafile:<sample>:area" convention, with metadata mapping each sample filename to
# an ATTRIBUTE_Sample_Type. Enough for the real processors to emit one annotation row
# and one abundance tab, without vendoring the engine's multi-MB real fixtures.
_INPUTS: dict[str, bytes] = {
    "annotations.csv": b"id,compound_name,score\n1,caffeine,0.9",
    "gnps_feature_table_reformated.csv": b"row ID,row m/z\n1,195.0",
    "gnps_merged_results.tsv": b"#Scan#\tCompound_Name\tMQScore\n1\tCaffeine\t0.95",
    "mzmine_full_feature_table.csv": (
        b"id,datafile:sampleA:area,datafile:sampleB:area\n1,100.0,200.0"
    ),
    "metadata.csv": b"filename,ATTRIBUTE_Sample_Type\nsampleA,blank\nsampleB,sample",
}


@pytest.fixture
def seeded_storage() -> InMemoryBatchStorage:
    """An in-memory store holding the minimal real input tables for batch ``b1``."""
    storage = InMemoryBatchStorage()
    for filename, data in _INPUTS.items():
        ctype = (
            "text/tab-separated-values"
            if filename.endswith(".tsv")
            else "text/csv"
        )
        storage.upload("b1", filename, data, content_type=ctype)
    return storage


def test_pipeline_runs_against_the_real_engine(
    seeded_storage: InMemoryBatchStorage,
) -> None:
    # No fake_engine fixture here: the pipeline's lazy imports resolve to the real
    # mf_ai_engine, and the processors are built through the service's own seam — so
    # this exercises the real engine API end to end, the way /process does.
    from mf_ai_engine.processors import ANNOTATION_COLUMNS

    from mf_ai_service.core.engine import (
        get_abundance_processor,
        get_annotation_processor,
    )

    outputs = run_pipeline(
        "b1",
        seeded_storage,
        get_annotation_processor(),
        get_abundance_processor(),
    )

    assert set(outputs) == {RESULTS_OUTPUT}
    workbook = load_workbook(outputs[RESULTS_OUTPUT])
    # The annotations tab, then one abundance tab for the auto-selected grouping field.
    assert workbook.sheetnames == [ANNOTATIONS_SHEET, _ABUNDANCE_TAB]

    # The annotations tab's header is the engine's *own* output schema (not a copy the
    # service keeps), and the single feature flows through with its passthrough values.
    ann_rows = [
        list(row)
        for row in workbook[ANNOTATIONS_SHEET].iter_rows(values_only=True)
    ]
    assert ann_rows[0] == list(ANNOTATION_COLUMNS)
    assert len(ann_rows) == 2  # header + the one annotated feature
    feature_row = ann_rows[1]
    assert feature_row[ANNOTATION_COLUMNS.index("Feature ID")] == 1
    assert feature_row[ANNOTATION_COLUMNS.index("Compound MZmine")] == "caffeine"
    assert feature_row[ANNOTATION_COLUMNS.index("Compound GNPS")] == "Caffeine"

    # The abundance tab: Feature ID plus the two sample-type columns, each the mean of
    # its group's per-sample areas (one sample per group here, so the value itself).
    abund_rows = [
        list(row)
        for row in workbook[_ABUNDANCE_TAB].iter_rows(values_only=True)
    ]
    assert abund_rows == [
        ["Feature ID", "blank", "sample"],
        [1, 100.0, 200.0],
    ]
