"""Collection orchestration.

Ties the source adapters, normalization, classification, filtering, storage,
deduplication and coverage layers into one run. Not part of the structure
sketch in the build spec, but the orchestration has to live somewhere, and
keeping it out of ``sources/`` keeps the adapters free of pipeline concerns.
"""

from backend.collection.coverage import (
    SourceCoverage,
    WindowCoverage,
    compute_source_coverage,
    compute_window_coverage,
)
from backend.collection.pipeline import (
    CollectionPipeline,
    CollectionReport,
    SourceRunReport,
)

__all__ = [
    "CollectionPipeline",
    "CollectionReport",
    "SourceRunReport",
    "SourceCoverage",
    "WindowCoverage",
    "compute_source_coverage",
    "compute_window_coverage",
]
