#!/usr/bin/env python3

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Script to analyze elbencho filesystem benchmark results.

Pool tasks parse the result files into the results document; every table,
plot and live report renders from that document (``start_document_render``),
also for ``--from-json``.

Optional fields capture nv-elbencho-sweep / _elbencho_functions.sh log lines when
present in .out files: write-only dir, read-from path, treescan stats (raw + parsed).
Treescan may appear only in per-task job .out files; when the aggregate CSV .out
lacks it, the result directory is scanned for a Treescan line in a sibling .out that
matches the same io_size and datestamp as the benchmark being parsed (see
``apply_treescan_from_directory_scan``).
"""

from __future__ import annotations

import argparse
import csv
import glob
import math
import os
import re
import sys
from pathlib import Path
import traceback
from collections import defaultdict
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field, fields, replace
from functools import partial
from itertools import chain
from typing import (
    Any,
    Callable,
    DefaultDict,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypedDict,
    Union,
    cast,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Bootstrap must precede runtime dependencies, including imports for plotting.
# pylint: disable=wrong-import-position,wrong-import-order
from lib.report_cli import extract_elbencho_parser, prepare_report_runtime

if __name__ == "__main__":
    prepare_report_runtime(__file__, extract_elbencho_parser)

import matplotlib.pyplot as plt  # pylint: disable=wrong-import-position
from matplotlib.ticker import FuncFormatter
import numpy as np

# Local import after sys.path: repo root must be on path first.
# pylint: disable=wrong-import-position
from lib.project_version import UNKNOWN as UNKNOWN_VERSION
from lib.report_provenance import (
    VERSION_SUFFIX,
    recorded_result_version,
    with_versions,
)
from lib.report_pool import (
    InlineExecutor,
    captured,
    load_engine,
    replay,
    report_pool,
)
from lib.env_used_yaml import apply_env_used_to_metrics, load_env_used_yaml
from lib.filesystem_batch import (
    is_batch_document,
    report_documents,
    route_batch_report,
)
from lib.filesystem_report_options import (
    document_output_dir,
    resolve_report_options,
    unique_inputs,
    validate_analysis_arguments,
    validate_integer_filter,
    validate_report_inputs,
)
from lib import filesystem_results as results_json
from lib import filesystem_coordinates as fs_coordinates
from lib.filesystem_coordinates import (
    ENV_SWEEP_READ_FROM,
    PHASE_READ,
    PHASE_WRITE,
    PLAN_READ_FROM,
    IoDefinition,
    parse_io_definition,
    phase_plan,
    plan_runs_phase,
)
from lib.elbencho_json_results import (
    LatencyStats,
    PhaseResult,
    RateSpread,
    ServiceGroup,
    read_phase_results,
)
from lib.elbencho_live_results import LiveCSVError, LiveObjects, build_live_objects
from lib import elbencho_services as services_lib
from lib.elbencho_live_results import load_workers_tsv, null_live
from lib.elbencho_live_results import (
    analyze_document_live,
    document_aggregate_domain,
    document_phase_context,
    document_steady,
    live_domain_key,
)
from lib.elbencho_live_report import (
    DomainAnalysis,
    LiveAnalysis,
    LiveClientId,
    LiveDomainKey,
    LiveFileMetadata,
    write_client_summaries,
)
from lib.elbencho_live_plots import (
    plot_aggregate_timeseries,
    plot_client_ratio_heatmap,
    plot_client_timeseries,
    plot_fairness_timeseries,
)
from lib.elbencho_live_steady import (
    CLASS_ORDER,
    CLASS_PERSISTENT,
    CLASS_TRANSIENT,
    LatencySummary,
    PhaseContext,
    STEADY_REASON_TEXT,
    SteadyAnalysis,
    SteadyWindow,
    WindowSummary,
    WindowedClientDetail,
    WINDOW_30S,
    WINDOW_5S,
    WINDOW_INTERVAL,
    WINDOW_LABELS,
    WINDOW_SECONDS,
    analyze_steady,
    classified_clients,
    collect_windowed_client_detail,
    select_heatmap_rows,
    window_length_intervals,
)
from lib.join_datestamps import join_datestamps, join_datestamps_for_filename
from lib.parse_only_sizes import parse_only_sizes_filter
from lib.reporting_common import (
    PNG_SAVE_OPTIONS,
    histogram_axis_ranges,
    natural_key,
)
from lib.results_document import (
    LoadedDocument,
    document_from_data,
    effective_live_detail,
    recorded_options,
    sidecar_path,
)
from lib.stdout_report_file import (  # pylint: disable=wrong-import-position
    REPORT_TXT_FILENAME,
    mirror_stdout_to_file,
    remove_stale_report,
)
from lib.storage_target import (
    StorageTarget,
    guarded_document_target,
    guarded_report_target,
    storage_target_from_env,
)


class PlotMetadata(TypedDict):
    """Plotting metadata from metrics_metadata plus plot_metadata."""

    sn_or_mn_str: str
    sn_or_mn: str
    dio_or_bio: str
    io_mode_str: str
    io_order: str
    datestamps: Set[str]
    x_values: List[int]
    colors: List[str] | np.ndarray
    markers: List[str]
    x_label: str


# Matplotlib legend placement
LEGEND_LOC_CENTER_LEFT = (
    "center left"  # outside plot, to the right of axes (single-node)
)
LEGEND_LOC_LOWER_RIGHT = (
    "lower right"  # inside plot (multi-node throughput / IOPS vs. nodes)
)

# Elbencho CSV export: IO latency columns (values in microseconds)
_IO_LAT_US_COL_PREFIX = "IO lat us "
CSV_COL_IO_LAT_US_MIN = _IO_LAT_US_COL_PREFIX + "[min]"
CSV_COL_IO_LAT_US_AVG = _IO_LAT_US_COL_PREFIX + "[avg]"
CSV_COL_IO_LAT_US_MAX = _IO_LAT_US_COL_PREFIX + "[max]"
CSV_COL_TIME_MS_FIRST = "time ms [first]"
CSV_COL_TIME_MS_LAST = "time ms [last]"
CSV_COL_IOPS_LAST = "IOPS [last]"
CSV_COL_MIB_S_LAST = "MiB/s [last]"

# Labeled CSV uses "ISO date" in the first column; --nocsvlabels read-only runs omit the header.
_ELBE_CSV_LABEL_FIRST_CELL = "ISO date"
_ELBE_CSV_TS_FIRST_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")
_ELBE_CSV_KNOWN_PHASE_OPS = frozenset(
    {
        "READ",
        "WRITE",
        "SYNC",
        "MIGRATE",
        "FSYNC",
        "CREATE",
        "DELETE",
        "STAT",
        "LIST",
        "MKDIR",
        "RMDIR",
        "RMFILES",
        "REMOVE",
        "RENAME",
        "SYMLINK",
    }
)
# Offsets from the "operation" column match Statistics::printPhaseResultsToStringVec (elbencho).
# Phase block order: operation; time ms x2; entries/s x2; IOPS x2; MiB/s x2; CPU% x2; entries x2; MiB x2; ...
_ELBE_CSV_OFF_OP_TO_IOPS_FIRST = 5
_ELBE_CSV_OFF_OP_TO_MIBS_FIRST = 7
_ELBE_CSV_OFF_OP_TO_IO_LAT_MIN = 18
_ELBE_CSV_FILE_SIZE_COLS_BEFORE_OP = 8


def eprint(*args, **kwargs):
    """Print to stderr (for warnings, progress messages, etc.)."""
    print(*args, file=sys.stderr, **kwargs)


@dataclass
class ElbenchoMetrics:
    """Container for parsed Elbencho metrics."""

    # Core identification metadata
    nodes: int  # Node count from filename c_XXX
    io_size: str  # IO size from filename (can include comma for dif r/w sizes)
    threads: int  # Thread count from filename s_XXX
    io_depth: int  # IO depth from filename d_XXX (defaults to 1 for old format)
    operation: str  # Operation type (READ/WRITE)
    datestamp: str  # Datestamp from filename format YYYYMMDDZHHMISS
    is_multi_node: bool  # Whether this metric was from a multi-node run
    command: str  # The command used to run elbencho
    file_size_bytes: int  # file size in bytes
    direct_io: int  # Direct IO flag: 1 = DirectIO (dio), 0 = BufferedIO (bio)
    random_io: int  # Random IO flag: 1 = Random, 0 = Sequential

    # Throughput metrics
    iops: float  # IOPS [first] value
    throughput_mib_s: float  # MiB/s [first] value
    throughput_mb_s: float  # Converted to MB/s (the tables display it as GB/s)
    throughput_gbps: float  # Converted to Gb/s

    # Latency metrics (from .out file "IO latency" lines)
    min_lat_sec: float  # min latency in seconds
    avg_lat_sec: float  # avg latency in seconds
    max_lat_sec: float  # max latency in seconds

    # Latency percentiles (from "IO lat % us" line)
    lat_pct_1: float  # 1% latency in seconds
    lat_pct_50: float  # 50% latency in seconds
    lat_pct_75: float  # 75% latency in seconds
    lat_pct_99: float  # 99% latency in seconds

    # Configured phase duration (seconds), from --timelimit in CSV command or sweep log
    io_duration_sec: int = 0
    # Measured phase wall time from CSV: time ms [last] (ms from phase start to last completion); 0 if unknown
    phase_wall_duration_ms: int = 0
    # Measured time to first completion from CSV: time ms [first]; pairs with elbencho [first] IOPS/MiB/s stats
    phase_first_duration_ms: int = 0
    # Completion-based sweep phases selected by --run-to-completion.
    sweep_run_to_completion_option: bool = False
    # The [first] rates as found: None when the cell is absent, empty or
    # malformed (iops/throughput_mib_s default to 0 for the text reports).
    # Used by the results JSON only.
    iops_first: Optional[float] = None
    throughput_mib_s_first: Optional[float] = None
    # CSV time ms [first]/[last] as found: 0 is a measured submillisecond
    # phase, None an absent or malformed cell (the *_duration_ms fields above
    # use 0 for both). Used by the results JSON only.
    time_ms_first: Optional[int] = None
    time_ms_last: Optional[int] = None
    # elbencho [last] columns (aggregate until the slowest worker finished);
    # None when the CSV row has no such column. Used by the results JSON only.
    iops_last: Optional[float] = None
    throughput_mib_s_last: Optional[float] = None
    # Unmodified CSV command column (strip_hosts_from_command keeps --hosts
    # out of the tables but the results JSON records the argv as run).
    raw_command: str = ""
    # Which of "1", "50", "75", "99" the .out "IO lat % us" line provided.
    lat_pct_found: FrozenSet[str] = frozenset()
    # From a --jsonfile only (elbencho 3.4+); None for .csv/.out results.
    # elbencho_version is config.version; services is the results-document
    # "services" object (per-service elapsed, latency and rate spread).
    elbencho_version: Optional[str] = None
    services: Optional[Dict[str, Any]] = None

    # Optional sweep log annotations (from nv-elbencho-sweep / _elbencho_functions.sh .out text)
    write_only_data_dir: str = ""  # path from ELBENCHO_WRITE_ONLY_DATA_DIR=
    sweep_read_from_path: str = (
        ""  # path from Read-from: / ELBENCHO_SWEEP_READ_FROM= (do not infer from --treescan)
    )
    treescan_size_stats_line: str = (
        ""  # Treescan file sizes / first-file line (verbatim)
    )
    treescan_file_count: int = 0
    treescan_avg_bytes: int = 0
    treescan_min_bytes: int = 0
    treescan_max_bytes: int = 0
    treescan_first_file_bytes: int = 0  # when only first-file fallback line exists

    # Directory of the result files; tells same-named runs apart across inputs.
    result_dir: str = "."

    # Single-file mode annotations (from .out log lines)
    is_single_big_file: bool = False
    all_nodes_all_data: bool = False

    # Raw shared-workload configuration from env_used.yaml. These values are
    # intentionally separate from the effective per-execution metadata below.
    configured_file_layout: str = ""
    configured_files_per_node: str = ""
    configured_file_size: str = ""

    # The Workload/Lifecycle line fields of the execution's workload.tsv, as
    # recorded there: the null marker stays distinct from a valid zero.
    workload_layout: str = ""
    dataset_count_source: str = ""
    treefile_source: str = ""
    requested_files_per_node: str = ""
    effective_files_per_node: str = ""
    dataset_files_total: str = ""
    dataset_bytes_total: str = ""
    reader_nodes: str = ""
    reader_threads_per_node: str = ""
    reader_iodepth: str = ""
    completion_state: str = ""
    failure_cleanup_state: str = ""
    write_elapsed_time_ms: str = ""
    read_elapsed_time_ms: str = ""
    delete_expected_files: str = ""
    delete_completed_files: str = ""
    delete_elapsed_time_ms: str = ""
    delete_completion_state: str = ""
    write_delete_elapsed_time_ms: str = ""
    lifecycle_elapsed_time_ms: str = ""

    # Histogram data (optional, for visualization); latency histogram data
    # as {time_sec: count}
    histogram: Dict[float, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionCoordinates:
    """Coordinates and configured layout captured in one reified execution."""

    nodes: int
    io_size: str
    threads: int
    io_depth: int
    configured_layout: str


class AnnotatedSizeGroup(TypedDict):
    """One size-group bucket for plotting and reporting (from cluster_metrics_for_reporting)."""

    size_group: List[str]
    group_name: str
    metrics_by_size: Dict[str, List[ElbenchoMetrics]]


# is_multi_node -> operation -> direct_io -> annotated plot groups for reporting
ClusteredAnnotatedSizeGroups = DefaultDict[
    bool, DefaultDict[str, DefaultDict[int, List[AnnotatedSizeGroup]]]
]


def bytes_to_elbencho_size_string(file_size_bytes: int) -> str:
    """
    Convert a byte count to an Elbencho size string with appropriate suffix.

    Args:
        file_size_bytes: Size in bytes

    Returns:
        A string with an integer and a size suffix (K, M, or G)
        that most closely represents the input size
    """
    # Define the size units
    K = 1024
    M = 1024 * K
    G = 1024 * M

    # Find the appropriate unit
    if file_size_bytes >= G and file_size_bytes % G == 0:
        return f"{file_size_bytes // G}G"
    elif file_size_bytes >= M and file_size_bytes % M == 0:
        return f"{file_size_bytes // M}M"
    elif file_size_bytes >= K and file_size_bytes % K == 0:
        return f"{file_size_bytes // K}K"

    # If not an exact multiple, find the closest representation
    if file_size_bytes >= G:
        return f"{round(file_size_bytes / G)}G"
    elif file_size_bytes >= M:
        return f"{round(file_size_bytes / M)}M"
    else:
        return f"{max(1, round(file_size_bytes / K))}K"


# Matches elbencho CSV "command" field (--timelimit appears as quoted argv tokens)
TIMELIMIT_CMD_PATTERN_TUP = (
    re.compile(r'--timelimit"\s+"(\d+)"', re.IGNORECASE),
    re.compile(r"--timelimit=(\d+)", re.IGNORECASE),
    re.compile(r"--timelimit\s+(\d+)", re.IGNORECASE),
)

# Sweep summary line from print_elbencho_sweep_summary (lib/env_functions.sh)
_WR_IO_DURATION_LOG_RE = re.compile(
    r"(?:W/R IO Duration|Read IO Duration|Write IO Duration):\s*(\d+)"
)

# nv-elbencho-sweep / run_elbencho_io_sweep_iteration auxiliary lines (lib/_elbencho_functions.sh)
_RE_WRITE_ONLY_DATA_DIR = re.compile(
    r"^ELBENCHO_WRITE_ONLY_DATA_DIR=(.+)$", re.MULTILINE
)
_RE_TREESCAN_SIZES_LINE = re.compile(
    r"^Treescan file sizes \(bytes\):.*$", re.MULTILINE
)
_RE_TREESCAN_FIRST_FILE_LINE = re.compile(
    r"^Treescan first file size \(bytes\):.*$", re.MULTILINE
)
_RE_SWEEP_READ_FROM = re.compile(
    r"^(?:ELBENCHO_SWEEP_READ_FROM=|Read-from:\s*)(.+)$", re.MULTILINE
)
_RE_TREESCAN_SIZES_NUMS = re.compile(
    r"^Treescan file sizes \(bytes\): count=(\d+) avg=(\d+) min=(\d+) max=(\d+)\s*$"
)
_RE_TREESCAN_FIRST_FILE_NUM = re.compile(
    r"^Treescan first file size \(bytes\): (\d+)\s*$"
)

# nv-elbencho-sweep SLURM log: elbencho-<DS>-<max_nodes>-<nodes>-<io_size>-<jobid>.out
_SLURM_ELBENCHO_JOB_OUT_RE = re.compile(
    r"^elbencho-(\d{8}Z\d{6})-\d+-\d+-(.+)-\d+\.out$"
)
_WORKLOAD_METADATA_KEYS = (
    "dataset_count_source",
    "treefile_source",
    "treefile_cache_publish_outcome",
    "requested_files_per_node",
    "effective_files_per_node",
    "dataset_files_total",
    "dataset_bytes_total",
    "reader_nodes",
    "reader_threads_per_node",
    "reader_iodepth",
    "files_per_reader_node",
    "termination_mode",
    "configured_duration_seconds",
    "effective_timelimit_seconds",
    "completion_state",
    "failure_cleanup_state",
    "write_expected_files",
    "write_expected_bytes",
    "write_completed_files",
    "write_completed_bytes",
    "write_elapsed_time_ms",
    "write_completion_state",
    "read_expected_files",
    "read_expected_bytes",
    "read_completed_files",
    "read_completed_bytes",
    "read_elapsed_time_ms",
    "read_completion_state",
    "delete_expected_files",
    "delete_completed_files",
    "delete_elapsed_time_ms",
    "delete_completion_state",
    "write_delete_elapsed_time_ms",
    "lifecycle_elapsed_time_ms",
)
_WORKLOAD_DISTRIBUTED_CLEANUP_DEFAULTS = {
    "write_elapsed_time_ms": "null",
    "read_elapsed_time_ms": "null",
    "delete_expected_files": "null",
    "delete_completed_files": "null",
    "delete_elapsed_time_ms": "null",
    "delete_completion_state": "not_applicable",
    "write_delete_elapsed_time_ms": "null",
    "lifecycle_elapsed_time_ms": "null",
}
_WORKLOAD_LEGACY_METADATA_KEYS = frozenset(_WORKLOAD_METADATA_KEYS) - frozenset(
    _WORKLOAD_DISTRIBUTED_CLEANUP_DEFAULTS
)
_WORKLOAD_DECIMAL_OR_NULL_KEYS = frozenset(
    {
        "requested_files_per_node",
        "effective_files_per_node",
        "reader_nodes",
        "reader_threads_per_node",
        "reader_iodepth",
        "files_per_reader_node",
        "configured_duration_seconds",
        "effective_timelimit_seconds",
        "write_expected_files",
        "write_expected_bytes",
        "write_completed_files",
        "write_completed_bytes",
        "write_elapsed_time_ms",
        "read_expected_files",
        "read_expected_bytes",
        "read_completed_files",
        "read_completed_bytes",
        "read_elapsed_time_ms",
        "delete_expected_files",
        "delete_completed_files",
        "delete_elapsed_time_ms",
        "write_delete_elapsed_time_ms",
        "lifecycle_elapsed_time_ms",
    }
)
_WORKLOAD_DATASET_TOTAL_KEYS = frozenset({"dataset_files_total", "dataset_bytes_total"})
_WORKLOAD_ENUM_VALUES = {
    "dataset_count_source": frozenset({"configuration", "treefile"}),
    "treefile_source": frozenset(
        {"null", "cache_hit", "cache_miss_scan", "cache_unavailable_scan"}
    ),
    "treefile_cache_publish_outcome": frozenset(
        {
            "pending",
            "reused",
            "created",
            "already_present",
            "not_created",
            "not_applicable",
        }
    ),
    "termination_mode": frozenset(
        {"completion", "time_bounded_repeat", "single_pass_with_time_ceiling"}
    ),
    "completion_state": frozenset(
        {"pending", "completed", "incomplete", "not_applicable_time_based"}
    ),
    "failure_cleanup_state": frozenset({"not_needed", "completed", "failed"}),
    "write_completion_state": frozenset(
        {"not_started", "completed", "incomplete", "not_applicable"}
    ),
    "read_completion_state": frozenset(
        {
            "not_started",
            "completed",
            "incomplete",
            "not_applicable",
            "not_applicable_time_based",
        }
    ),
    "delete_completion_state": frozenset(
        {"not_started", "completed", "incomplete", "not_applicable"}
    ),
}
_CANONICAL_DECIMAL_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")


def _read_io_definition(path: Path) -> Optional[IoDefinition]:
    """Read the coordinates, layout and exports of one NNNN.sh."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        eprint(f"Warning: Failed to load reified execution {path}: {exc}")
        return None
    definition = parse_io_definition(content)
    if definition is None:
        eprint(f"Warning: Missing execution coordinates in {path}")
    return definition


def _execution_coordinates(definition: IoDefinition) -> ExecutionCoordinates:
    return ExecutionCoordinates(
        nodes=definition.nodes,
        io_size=definition.io_size,
        threads=definition.threads,
        io_depth=definition.io_depth,
        configured_layout=definition.configured_layout,
    )


def _parse_reified_execution(path: Path) -> Optional[ExecutionCoordinates]:
    """Read the coordinate tuple and configured layout from one NNNN.sh."""
    definition = _read_io_definition(path)
    return None if definition is None else _execution_coordinates(definition)


def _parse_workload_metadata(path: Path) -> Optional[Dict[str, str]]:
    """Read a validated subset of atomic NNNN.workload.tsv metadata."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        eprint(f"Warning: Failed to load workload metadata {path}: {exc}")
        return None
    parsed: Dict[str, str] = {}
    for line in lines:
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0] or parts[0] in parsed:
            eprint(f"Warning: Invalid workload metadata record in {path}")
            return None
        parsed[parts[0]] = parts[1]
    parsed_keys = set(parsed)
    if parsed_keys == _WORKLOAD_LEGACY_METADATA_KEYS:
        parsed.update(_WORKLOAD_DISTRIBUTED_CLEANUP_DEFAULTS)
    elif parsed_keys != set(_WORKLOAD_METADATA_KEYS):
        eprint(f"Warning: Incomplete or unknown workload metadata in {path}")
        return None
    if not all(_workload_value_is_valid(key, value) for key, value in parsed.items()):
        eprint(f"Warning: Invalid workload metadata value in {path}")
        return None
    if not _workload_cleanup_is_coherent(parsed):
        eprint(f"Warning: Contradictory workload cleanup metadata in {path}")
        return None
    return parsed


def _workload_value_is_valid(key: str, value: str) -> bool:
    """Validate one field using the workload metadata's documented domain."""
    if key in _WORKLOAD_DECIMAL_OR_NULL_KEYS:
        return value == "null" or bool(_CANONICAL_DECIMAL_RE.fullmatch(value))
    if key in _WORKLOAD_DATASET_TOTAL_KEYS:
        return value == "pending" or bool(_CANONICAL_DECIMAL_RE.fullmatch(value))
    allowed_values = _WORKLOAD_ENUM_VALUES.get(key)
    return allowed_values is not None and value in allowed_values


def _workload_completed_cleanup_is_coherent(metadata: Dict[str, str]) -> bool:
    """Validate exact counts and timings for a completed RMFILES phase."""
    required = (
        "delete_expected_files",
        "delete_completed_files",
        "delete_elapsed_time_ms",
        "write_elapsed_time_ms",
        "write_delete_elapsed_time_ms",
        "lifecycle_elapsed_time_ms",
    )
    if any(metadata[key] == "null" for key in required):
        return False
    if metadata["delete_expected_files"] != metadata["delete_completed_files"]:
        return False
    combined = int(metadata["write_elapsed_time_ms"]) + int(
        metadata["delete_elapsed_time_ms"]
    )
    if combined != int(metadata["write_delete_elapsed_time_ms"]):
        return False
    return True


def _workload_cleanup_is_coherent(metadata: Dict[str, str]) -> bool:
    """Reject contradictory distributed-cleanup states and counters."""
    state = metadata["delete_completion_state"]
    nullable = (
        "delete_expected_files",
        "delete_completed_files",
        "delete_elapsed_time_ms",
        "write_delete_elapsed_time_ms",
        "lifecycle_elapsed_time_ms",
    )
    if state == "not_applicable":
        return all(metadata[key] == "null" for key in nullable)
    if state == "not_started":
        return metadata["delete_expected_files"] != "null" and all(
            metadata[key] == "null" for key in nullable[1:]
        )
    if state == "completed":
        return _workload_completed_cleanup_is_coherent(metadata)
    if metadata["completion_state"] != "incomplete":
        return False
    return metadata["delete_expected_files"] != "null"


def _execution_workload_layout(
    coordinates: ExecutionCoordinates, metadata: Dict[str, str]
) -> str:
    """Return the explicit workload layout represented by execution metadata."""
    if metadata["dataset_count_source"] == "treefile":
        return "staged-tree"
    if coordinates.configured_layout:
        return coordinates.configured_layout
    return ""


def _execution_coordinate_key(
    nodes: int, io_size: str, threads: int, io_depth: int
) -> Tuple[int, str, int, int]:
    """Return the stable join key shared by metrics and NNNN.sh coordinates."""
    return (nodes, io_size, threads, io_depth)


def load_execution_workloads(
    result_dir: str,
) -> Dict[Tuple[int, str, int, int], Tuple[ExecutionCoordinates, Dict[str, str]]]:
    """Load workload metadata indexed by reified execution coordinates."""
    workloads = {}
    executions_dir = Path(result_dir) / "executions"
    for execution_path in sorted(executions_dir.glob("[0-9]*.sh")):
        if not execution_path.stem.isdigit():
            continue
        metadata_path = execution_path.with_suffix(".workload.tsv")
        if not metadata_path.is_file():
            continue
        coordinates = _parse_reified_execution(execution_path)
        metadata = _parse_workload_metadata(metadata_path)
        if coordinates is None or metadata is None:
            continue
        key = _execution_coordinate_key(
            coordinates.nodes,
            coordinates.io_size,
            coordinates.threads,
            coordinates.io_depth,
        )
        if key in workloads:
            eprint(
                f"Warning: Duplicate reified execution coordinates in {execution_path}"
            )
            continue
        workloads[key] = (coordinates, metadata)
    return workloads


def metric_display_file_size_bytes(metric: ElbenchoMetrics) -> int:
    """Bytes to show in File Size headers: treescan avg, else first-file, else CSV."""
    if metric.treescan_avg_bytes > 0:
        return metric.treescan_avg_bytes
    if metric.treescan_first_file_bytes > 0:
        return metric.treescan_first_file_bytes
    return metric.file_size_bytes


def file_size_header_prefix_for_metrics(metrics: List[ElbenchoMetrics]) -> str:
    """Return header prefix: 'Single File Size: ', 'Avg File Size: ', or 'File Size: '."""
    if any(m.is_single_big_file for m in metrics):
        return "Single File Size: "
    if any(m.treescan_avg_bytes > 0 for m in metrics):
        return "Avg File Size: "
    return "File Size: "


def _all_nodes_all_data_suffix(metrics: List[ElbenchoMetrics]) -> str:
    """Return ' (all-nodes-all-data)' when the flag is set, else ''."""
    if any(m.all_nodes_all_data for m in metrics):
        return " (all-nodes-all-data)"
    return ""


def _apply_treescan_numeric_fields(metric: ElbenchoMetrics, raw_line: str) -> None:
    """Populate treescan_* int fields from one treescan summary line."""
    stripped = raw_line.strip()
    full = _RE_TREESCAN_SIZES_NUMS.match(stripped)
    if full:
        metric.treescan_file_count = int(full.group(1))
        metric.treescan_avg_bytes = int(full.group(2))
        metric.treescan_min_bytes = int(full.group(3))
        metric.treescan_max_bytes = int(full.group(4))
        return
    first_only = _RE_TREESCAN_FIRST_FILE_NUM.match(stripped)
    if first_only:
        metric.treescan_first_file_bytes = int(first_only.group(1))


def _sorted_unique_datestamp_path_pairs(
    metrics: List[ElbenchoMetrics], path_attr: str
) -> List[Tuple[str, str]]:
    """Unique (datestamp, path) pairs for write-only dir or read-from path; sorted."""
    seen: Set[Tuple[str, str]] = set()
    out: List[Tuple[str, str]] = []
    for m in metrics:
        raw = getattr(m, path_attr, "") or ""
        path = raw.strip()
        if not path:
            continue
        pair = (m.datestamp, path)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    out.sort(key=lambda p: (p[0], p[1]))
    return out


def print_sweep_auxiliary_lines_for_metrics(op_metrics: List[ElbenchoMetrics]) -> None:
    """Echo write-only / read-from paths when present (one line per datestamp + path)."""
    for ds, path in _sorted_unique_datestamp_path_pairs(
        op_metrics, "write_only_data_dir"
    ):
        print(f"ELBENCHO_WRITE_ONLY_DATA_DIR (datestamp {ds}): {path}")
    for ds, path in _sorted_unique_datestamp_path_pairs(
        op_metrics, "sweep_read_from_path"
    ):
        # Pre-batch read-only runs that never recorded a path say "unknown".
        if path != "unknown":
            print(f"Read-from (datestamp {ds}): {path}")


def print_workload_metadata_for_metrics(op_metrics: List[ElbenchoMetrics]) -> None:
    """Print explicit per-execution layout, volume, and reader topology."""
    records = {
        (
            metric.workload_layout,
            metric.dataset_count_source,
            metric.treefile_source,
            metric.requested_files_per_node,
            metric.effective_files_per_node,
            metric.dataset_files_total,
            metric.dataset_bytes_total,
            metric.reader_nodes,
            metric.reader_threads_per_node,
            metric.reader_iodepth,
            metric.write_elapsed_time_ms,
            metric.read_elapsed_time_ms,
            metric.delete_expected_files,
            metric.delete_completed_files,
            metric.delete_elapsed_time_ms,
            metric.delete_completion_state,
            metric.write_delete_elapsed_time_ms,
            metric.lifecycle_elapsed_time_ms,
            metric.completion_state,
            metric.failure_cleanup_state,
        )
        for metric in op_metrics
        if metric.workload_layout
    }
    for record in sorted(records):
        (
            layout,
            count_source,
            treefile_source,
            requested,
            effective,
            files,
            byte_count,
            nodes,
            threads,
            depth,
            write_elapsed,
            read_elapsed,
            delete_expected,
            delete_completed,
            delete_elapsed,
            delete_state,
            write_delete_elapsed,
            lifecycle_elapsed,
            completion_state,
            fallback_state,
        ) = record
        print(
            "Workload: "
            f"layout={layout} dataset_count_source={count_source} "
            f"treefile_source={treefile_source} "
            f"requested_files_per_node={requested} "
            f"effective_files_per_node={effective} dataset_files={files} "
            f"dataset_bytes={byte_count} reader_nodes={nodes} "
            f"reader_threads_per_node={threads} reader_iodepth={depth}"
        )
        print(
            "Lifecycle: "
            f"write_elapsed_ms={write_elapsed} read_elapsed_ms={read_elapsed} "
            f"delete_expected_files={delete_expected} "
            f"delete_completed_files={delete_completed} "
            f"delete_elapsed_ms={delete_elapsed} "
            f"write_delete_elapsed_ms={write_delete_elapsed} "
            f"lifecycle_elapsed_ms={lifecycle_elapsed} "
            f"delete_state={delete_state} completion_state={completion_state} "
            f"fallback_state={fallback_state}"
        )


def apply_sweep_auxiliary_log_lines(
    content: str, metrics: List[ElbenchoMetrics]
) -> None:
    """Fill optional sweep fields from .out log lines (write-only, read-from, treescan stats)."""
    if not metrics:
        return
    wo = _RE_WRITE_ONLY_DATA_DIR.search(content)
    rf = _RE_SWEEP_READ_FROM.search(content)
    ts_line = _RE_TREESCAN_SIZES_LINE.search(content)
    if not ts_line:
        ts_line = _RE_TREESCAN_FIRST_FILE_LINE.search(content)
    for metric in metrics:
        if wo:
            metric.write_only_data_dir = wo.group(1).strip()
        if rf:
            metric.sweep_read_from_path = rf.group(1).strip()
        if ts_line:
            raw_ts = ts_line.group(0).strip()
            metric.treescan_size_stats_line = raw_ts
            _apply_treescan_numeric_fields(metric, raw_ts)


def _out_basename_without_ext(path: str) -> str:
    base = os.path.basename(path)
    return base[:-4] if base.endswith(".out") else base


def _treescan_sibling_out_paths(
    out_paths: Sequence[str], target_io: str, target_ds: str
) -> List[str]:
    """Paths to .out files tied to this io_size and datestamp (merged name or SLURM log)."""
    found: List[str] = []
    for path in out_paths:
        base = os.path.basename(path)
        stem = _out_basename_without_ext(path)
        params = parse_benchmark_filename(stem)
        if (
            params
            and params["io_size"] == target_io
            and params["datestamp"] == target_ds
        ):
            found.append(path)
            continue
        job_m = _SLURM_ELBENCHO_JOB_OUT_RE.match(base)
        if job_m and job_m.group(1) == target_ds and job_m.group(2) == target_io:
            found.append(path)
    return sorted(found)


def _apply_first_treescan_line_from_out_file(
    path: str,
    metrics: List[ElbenchoMetrics],
    required_result_name: str = "",
) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return False
    if required_result_name and required_result_name not in content:
        return False
    ts_line = _RE_TREESCAN_SIZES_LINE.search(content)
    if not ts_line:
        ts_line = _RE_TREESCAN_FIRST_FILE_LINE.search(content)
    if not ts_line:
        return False
    raw_ts = ts_line.group(0).strip()
    for metric in metrics:
        metric.treescan_size_stats_line = raw_ts
        _apply_treescan_numeric_fields(metric, raw_ts)
    return True


def apply_treescan_from_directory_scan(
    result_dir: str,
    metrics: List[ElbenchoMetrics],
    base_filename: str = "",
) -> None:
    """Fill treescan_* from a sibling .out when the aggregate benchmark .out omits Treescan.

    SLURM step logs (e.g. elbencho-<date>-<max>-<nodes>-r64K-<jobid>.out) often include
    ``Treescan file sizes`` while the merged elbencho-r64K-c_*.out may not.
    Per-execution dispatch also searches executions/NNNN.log and requires the
    exact benchmark result name before applying its treescan metadata.

    Prefers .out files that match this batch's io_size and datestamp so multi-io-size
    sweeps do not reuse another size's treescan (sorted glob would otherwise favor e.g.
    ``1M`` over ``r64K``).
    """
    if not metrics:
        return
    if any(
        m.treescan_avg_bytes > 0 or m.treescan_first_file_bytes > 0 for m in metrics
    ):
        return
    out_paths = sorted(glob.glob(os.path.join(result_dir, "*.out")))
    target_io = metrics[0].io_size
    target_ds = metrics[0].datestamp
    preferred = _treescan_sibling_out_paths(out_paths, target_io, target_ds)
    for path in preferred:
        if _apply_first_treescan_line_from_out_file(path, metrics):
            return
    if base_filename:
        # Per-execution dispatch writes operator treescan statistics to
        # executions/NNNN.log. Match the log to this result by the .out name
        # printed near the start of that same execution.
        target_result_name = f"{os.path.basename(base_filename)}.out"
        execution_logs = [
            path
            for path in sorted(
                glob.glob(os.path.join(result_dir, "executions", "*.log"))
            )
            if os.path.splitext(os.path.basename(path))[0].isdigit()
        ]
        for path in execution_logs:
            if _apply_first_treescan_line_from_out_file(
                path, metrics, target_result_name
            ):
                return
    if not preferred:
        for path in out_paths:
            if _apply_first_treescan_line_from_out_file(path, metrics):
                return


def parse_timelimit_seconds_from_command(command: str) -> int:
    """Return --timelimit value from an elbencho command string, or 0 if absent."""
    if not command:
        return 0
    for pattern in TIMELIMIT_CMD_PATTERN_TUP:
        match = pattern.search(command)
        if match:
            return int(match.group(1))
    return 0


def section_duration_label_sec(metrics: List[ElbenchoMetrics]) -> str:
    """Return '300s - ' style fragment for text section headers, or '' if unknown."""
    values = sorted({m.io_duration_sec for m in metrics if m.io_duration_sec > 0})
    if not values:
        return ""
    if len(values) == 1:
        return f"{values[0]}s - "
    return f"{values[0]}-{values[-1]}s - "


def _phase_wall_duration_ms_from_csv_row(row: Dict[str, str]) -> int:
    """Return READ/WRITE wall duration (ms): phase start to last completion via time ms [last].

    time ms [first] is the first thread's completion time; last-first is only the straggler span.
    """
    raw_last = row.get(CSV_COL_TIME_MS_LAST, "")
    if not raw_last:
        return 0
    try:
        last_ms = int(float(raw_last))
    except (ValueError, TypeError):
        return 0
    return last_ms if last_ms > 0 else 0


def _phase_first_duration_ms_from_csv_row(row: Dict[str, str]) -> int:
    """Return ms from phase start to first completion via CSV time ms [first]."""
    raw_first = row.get(CSV_COL_TIME_MS_FIRST, "")
    if not raw_first:
        return 0
    try:
        first_ms = int(float(raw_first))
    except (ValueError, TypeError):
        return 0
    return first_ms if first_ms > 0 else 0


def format_dur_xmys_ms(wall_ms: int) -> str:
    """Format wall-clock milliseconds as XmYs using whole seconds (rounded), or '' if unknown."""
    if wall_ms <= 0:
        return ""
    total_sec = max(0, int(round(wall_ms / 1000)))
    minutes, seconds = divmod(total_sec, 60)
    return f"{minutes}m{seconds}s"


def _metric_should_show_csv_phase_dur(metric: ElbenchoMetrics) -> bool:
    """Whether Dur / DurTot columns should include CSV phase times for this row.

    - **Dur** uses ``phase_first_duration_ms`` (CSV ``time ms [first]``), aligned with elbencho
      ``[first]`` IOPS/MiB/s.
    - **DurTot** uses ``phase_wall_duration_ms`` (CSV ``time ms [last]``), total wall time to last
      completion.

    - If ``env_used.yaml`` has ``run_to_completion_option: 1`` (``--run-to-completion``), we show
      these columns whenever at least one of the phase times is set (see ``apply_env_used_to_metrics``).
    - Single-big-file **buffered** IO: the read phase omits ``--infloop``, so wall time is driven by one
      logical pass (file size / aggregate rate), not by ``--timelimit`` even when timelimit appears in
      the command line. Show columns whenever we have a phase time (``is_single_big_file``
      from CSV or ``env_used.yaml`` via ``apply_env_used_to_metrics``).
    - Otherwise: show only when there is no configured phase duration (``io_duration_sec == 0``
      after CSV command + optional ``W/R IO Duration`` in ``.out``), so timed sweeps keep the columns off.
    """
    if metric.phase_wall_duration_ms <= 0 and metric.phase_first_duration_ms <= 0:
        return False
    if metric.sweep_run_to_completion_option:
        return True
    if metric.is_single_big_file and metric.direct_io == 0:
        return True
    return metric.io_duration_sec == 0


def section_file_size_label_bytes(metrics: List[ElbenchoMetrics]) -> str:
    """Return 'File Size: 1G - ' or 'Avg File Size: 49M - ' for text headers, or ''.

    Prefers treescan avg (or first-file fallback) over CSV file_size_bytes when set.
    """
    values = sorted(
        {
            metric_display_file_size_bytes(m)
            for m in metrics
            if metric_display_file_size_bytes(m) > 0
        }
    )
    if not values:
        return ""
    prefix = file_size_header_prefix_for_metrics(metrics)
    suffix = _all_nodes_all_data_suffix(metrics)
    if len(values) == 1:
        return f"{prefix}{bytes_to_elbencho_size_string(values[0])}{suffix} - "
    low = bytes_to_elbencho_size_string(values[0])
    high = bytes_to_elbencho_size_string(values[-1])
    return f"{prefix}{low}-{high}{suffix} - "


def strip_hosts_from_command(command: str) -> str:
    """Remove --hosts and its (potentially very long) value from a command string.

    Handles both quoted ("--hosts" "value") and unquoted (--hosts value) forms,
    as well as --hosts=value variants. The hosts list can contain hundreds of
    IPs and adds noise to reports.
    """
    if not command:
        return ""
    # Quoted forms (elbencho COMMAND LINE format): "--hosts" "value" or "--hosts=value"
    result = re.sub(r'\s*"--hosts"\s+"[^"]*"', "", command)
    result = re.sub(r'\s*"--hosts=[^"]*"', "", result)
    # Unquoted forms (fallback): --hosts value or --hosts=value
    result = re.sub(r"\s*--hosts\s+\S+", "", result)
    result = re.sub(r"\s*--hosts=\S+", "", result)
    return result


def normalize_time(time_str: str) -> float:
    """Convert time string (with units) to seconds."""
    if not time_str:
        return 0.0

    # Handle microsecond format (e.g., "12345us")
    if "us" in time_str:
        return float(time_str.replace("us", "")) / 1_000_000

    # Handle millisecond format (e.g., "123.4ms")
    if "ms" in time_str:
        return float(time_str.replace("ms", "")) / 1_000

    # Handle second format (e.g., "1.23s")
    if "s" in time_str and not time_str.endswith("us") and not time_str.endswith("ms"):
        return float(time_str.replace("s", ""))

    # If no unit is provided, assume seconds
    try:
        return float(time_str)
    except ValueError as exc:
        raise ValueError(f"Invalid time format: {time_str}") from exc


def normalize_throughput_to_mb(mib_per_sec: float) -> float:
    """Convert MiB/s to MB/s (1 MiB = 1.048576 MB).

    Note: This value is stored in MB/s but displayed as GB/s.
    """
    return mib_per_sec * 1.048576


def mib_to_gbps(mib_per_sec: float) -> float:
    """Convert MiB/s to Gbps (1 MiB = 8.388608 Mbit)."""
    return (mib_per_sec * 8.388608) / 1000


def mb_s_to_gb_s(mb_per_sec: float) -> float:
    """Convert MB/s to GB/s (1 GB = 1000 MB)."""
    return mb_per_sec / 1000


def format_gb_s(gb_per_sec: float) -> str:
    """Format GB/s value with 4 significant figures for consistency with Gb/s column."""
    return format_with_sig_figs(gb_per_sec, 4)


def _format_tick_with_commas(value, pos):  # pylint: disable=unused-argument
    """Format tick label with comma thousands separator for integer-like values.

    Args:
        value: The tick value
        pos: The tick position (required by FuncFormatter but unused)

    Returns:
        Formatted string with commas for values >= 1
    """
    # For integer-like values >= 1, format with commas
    if value >= 1 or value == 0:
        return f"{int(value):,}"
    # For fractional values, use appropriate decimal precision
    elif value >= 0.1:
        return f"{value:.1f}"
    else:
        return f"{value:.2f}"


def _apply_lat_pct_fragments_to_result(
    result: Dict[str, Any], percentiles_str: str
) -> None:
    """Fill lat_pct_* from elbencho IO lat % us line content (values in microseconds)."""
    for pct_item in percentiles_str.split():
        if "<=" not in pct_item:
            continue
        pct, value = pct_item.split("<=", 1)
        pct = pct.strip("%")
        sec = float(value) / 1_000_000
        if pct == "1":
            result["lat_pct_1"] = sec
        elif pct == "50":
            result["lat_pct_50"] = sec
        elif pct == "75":
            result["lat_pct_75"] = sec
        elif pct == "99":
            result["lat_pct_99"] = sec


def _parse_op_hist_fragment(hist_str: str) -> Dict[float, int]:
    """Parse elbencho IO lat hist line fragment into {time_sec: count}."""
    hist_data: Dict[float, int] = {}
    for hist_item in hist_str.split(","):
        hist_item = hist_item.strip()
        if ": " not in hist_item:
            continue
        time_us, count = hist_item.split(": ", 1)
        time_sec = float(time_us) / 1_000_000
        hist_data[time_sec] = hist_data.get(time_sec, 0) + int(count)
    return hist_data


def parse_io_latency_section(content: str, operation: str) -> Dict[str, Any]:
    """Parse the IO latency section from an Elbencho .out file.

    Returns a dictionary with min_lat, avg_lat, max_lat, percentiles, and
    histogram.
    """
    result: Dict[str, Any] = {
        "min_lat_sec": 0.0,
        "avg_lat_sec": 0.0,
        "max_lat_sec": 0.0,
        "lat_pct_1": 0.0,
        "lat_pct_50": 0.0,
        "lat_pct_75": 0.0,
        "lat_pct_99": 0.0,
        "histogram": {},
    }

    # Find the operation section
    op_start = content.find(f"{operation}")
    if op_start == -1:
        return result

    # Extract content from operation start to next operation or end of file
    next_op = content.find("OPERATION", op_start + 1)
    if next_op != -1:
        op_content = content[op_start:next_op]
    else:
        op_content = content[op_start:]

    # Find IO latency line and extract min, avg, max values
    io_lat_match = re.search(
        r"IO latency\s+: \[ min=([^ ]+) avg=([^ ]+) max=([^ ]+) \]", op_content
    )
    if io_lat_match:
        min_lat, avg_lat, max_lat = io_lat_match.groups()
        result["min_lat_sec"] = normalize_time(min_lat)
        result["avg_lat_sec"] = normalize_time(avg_lat)
        result["max_lat_sec"] = normalize_time(max_lat)

    # Find IO latency percentiles
    io_lat_pct_match = re.search(r"IO lat % us\s+: \[ ([^\]]+) \]", op_content)
    if io_lat_pct_match:
        _apply_lat_pct_fragments_to_result(result, io_lat_pct_match.group(1))

    # Find IO latency histogram
    io_lat_hist_match = re.search(r"IO lat hist\s+: \[ ([^\]]+) \]", op_content)
    if io_lat_hist_match:
        result["histogram"] = _parse_op_hist_fragment(io_lat_hist_match.group(1))

    return result


def _metric_concurrency(metric: ElbenchoMetrics) -> int:
    """Total IO concurrency (threads * io_depth) for histogram grouping and labels."""
    return metric.threads * metric.io_depth


def _latency_hist_concurrency_label(io_size: str, concurrency: int) -> str:
    """Format primary latency-histogram legend line (io size, concurrency)."""
    return f"{io_size}, {concurrency}c"


def plot_latency_histograms(
    annotated_size_group: AnnotatedSizeGroup,
    output_dir: str,
    is_multi_node: bool,
    operation: str,
    direct_io: int,
    random_io: int,
) -> None:
    """Generate latency histogram plots for a group of IO sizes.

    Args:
        annotated_size_group: Metrics grouped by IO size for one plot/report bucket
        output_dir: Directory to save plots
        is_multi_node: Whether this is a multi-node run
        operation: Operation type (READ or WRITE)
        direct_io: Whether this is a direct IO run
        random_io: Whether this is a random IO run
    """
    metadata = plot_metadata(is_multi_node, direct_io, random_io, annotated_size_group)

    # Generate a color map that will be consistent across all plots
    # Map (io_size, concurrency) to colors; concurrency = threads * io_depth
    # NOTE: categorize_sizes() already sorted size_group with iosize_sorter and operation.
    all_hist_series_keys = sorted(
        {
            (m.io_size, _metric_concurrency(m))
            for m in chain.from_iterable(
                annotated_size_group["metrics_by_size"].values()
            )
        },
        key=lambda x: (iosize_sorter(x[0], operation), x[1]),
    )
    colors = metadata["colors"]
    n_colors = len(colors)
    series_key_to_color = {
        key: colors[i % n_colors] for i, key in enumerate(all_hist_series_keys)
    }

    # Count the number of node/thread values (i.e. the x-axis values
    # of the other plots) within our metrics data that have metrics
    # for every size value in size_group.
    potential_plot_values = sorted(
        {
            metric.nodes if is_multi_node else metric.threads
            for metric in chain.from_iterable(
                annotated_size_group["metrics_by_size"].values()
            )
            if all(
                any(
                    (
                        m.nodes == metric.nodes
                        if is_multi_node
                        else m.threads == metric.threads
                    )
                    for m in ms_for_size
                )
                for ms_for_size in annotated_size_group["metrics_by_size"].values()
            )
        }
    )

    # Select up to 5 values to plot, including min and max
    plot_values = []
    if len(potential_plot_values) <= 5:
        # If we have 5 or fewer values, use all of them
        plot_values = potential_plot_values
    else:
        # Always include min and max
        min_value = potential_plot_values[0]
        max_value = potential_plot_values[-1]

        # Select up to 3 values evenly distributed between min and max (reduced from 4)
        if len(potential_plot_values) > 2:
            middle_values = potential_plot_values[1:-1]
            step_size = max(1, len(middle_values) // 3)
            selected_middle = middle_values[::step_size][:3]  # Take up to 3 values
            plot_values = [min_value] + selected_middle + [max_value]

    # Now we basically turn the metrics_by_size grouping inside out,
    # and group by node/thread count (i.e. the x-axis values of the
    # other plots) and then (io_size, concurrency).  We also filter here for only metrics
    # containing the selected node/thread counts.

    metrics_by_value_and_size = defaultdict(partial(defaultdict, list))
    for metric in chain.from_iterable(annotated_size_group["metrics_by_size"].values()):
        node_or_thread_count = metric.nodes if is_multi_node else metric.threads
        if node_or_thread_count not in plot_values:
            continue
        metrics_by_value_and_size[node_or_thread_count][
            (metric.io_size, _metric_concurrency(metric))
        ].append(metric)

    # Calculate a reasonable figure size based on number of subplots and legend entries.
    # Each (io_size, concurrency) combo contributes up to 3 legend entries (data + 50% + 99%).
    num_plots = len(plot_values)
    num_combos = len(all_hist_series_keys)
    max_legend_entries = num_combos * 3
    legend_ncol = 1 + max_legend_entries // 12
    legend_rows = math.ceil(max_legend_entries / legend_ncol)
    fig_width = 10  # Fixed width
    subplot_height = max(2.5, 2.5 + 0.15 * max(0, legend_rows - 6))
    fig_height = min(40, max(8, subplot_height * num_plots + 1.5))

    # Create figure and axes - don't use sharex initially so we can set custom limits
    fig, axes = plt.subplots(
        num_plots,
        1,
        figsize=(fig_width, fig_height),
        constrained_layout=True,  # Use constrained_layout for better spacing
    )

    # Handle case with only one subplot
    if num_plots == 1:
        axes = [axes]

    # Add title
    fig.suptitle(
        f"{operation} Lat. Hist - "
        f'{annotated_size_group["group_name"]} '
        f'{metadata["io_order"]} - '
        f'{metadata["io_mode_str"]} - '
        f'{join_datestamps(metadata["datestamps"])}',
        fontsize=14,
    )

    # Gather histogram data bounds for consistent axes across subplots.
    axis_series = []
    for value in plot_values:
        value_metrics = chain.from_iterable(metrics_by_value_and_size[value].values())
        for metric in value_metrics:
            if not metric.histogram:
                continue
            sorted_items = sorted(
                [
                    (float(k), v)
                    for k, v in metric.histogram.items()
                    if isinstance(k, (str, float, int)) and isinstance(v, (int, float))
                ]
            )
            if not sorted_items:
                continue
            x_values = [item[0] * 1000 for item in sorted_items]  # Convert to ms
            y_values = [item[1] for item in sorted_items]
            axis_series.append((x_values, y_values))

    axis_ranges = histogram_axis_ranges(axis_series)
    global_min_latency = axis_ranges["min_latency"]
    global_max_latency = axis_ranges["max_latency"]
    global_min_count = axis_ranges["min_count"]
    global_max_count = axis_ranges["max_count"]

    # For each value, plot all size histograms
    for i, value in enumerate(plot_values):
        ax = axes[i]

        # Lines and percentile metadata keyed by (io_size, concurrency)
        series_lines = {}
        # Dictionary to store percentile lines for each (IO size, concurrency) combo
        percentile_lines = {}

        # Group by (IO size, concurrency) and sort by size then concurrency
        sorted_series_keys = sorted(
            metrics_by_value_and_size[value].keys(),
            key=lambda x: (iosize_sorter(x[0], operation), x[1]),
        )

        # Plot metrics in sorted (IO size, concurrency) order for consistency
        for io_size, concurrency in sorted_series_keys:
            for metric in metrics_by_value_and_size[value][(io_size, concurrency)]:
                # Convert histogram to sorted list of (latency, count) pairs
                sorted_items = sorted(
                    [
                        (float(k), v)
                        for k, v in metric.histogram.items()
                        if isinstance(k, (str, float, int))
                        and isinstance(v, (int, float))
                    ]
                )

                if not sorted_items:
                    continue

                x = [item[0] * 1000 for item in sorted_items]  # Convert to ms
                y = [item[1] for item in sorted_items]

                # Plot as line with markers with consistent color for this series
                combo_key = (metric.io_size, _metric_concurrency(metric))
                color = series_key_to_color[combo_key]
                label = _latency_hist_concurrency_label(io_size, concurrency)
                line = ax.plot(x, y, "-o", markersize=3, label=label, color=color)[0]

                # Store the line for the legend
                if combo_key not in series_lines:
                    series_lines[combo_key] = line

                    # Store percentile lines for this (IO size, concurrency) combo
                    percentile_lines[combo_key] = {}

                    # Only add 50% and 99% percentile lines for each series
                    if metric.lat_pct_50 > 0 and metric.lat_pct_99 > 0:
                        # 50% percentile
                        pct50_ms = metric.lat_pct_50 * 1000  # Convert to ms
                        # Format label value
                        if pct50_ms < 0.1:
                            pct50_formatted = f"{pct50_ms:.3f}"
                        elif pct50_ms < 1:
                            pct50_formatted = f"{pct50_ms:.2f}"
                        else:
                            pct50_formatted = f"{pct50_ms:.1f}"

                        # Draw 50% line with same color as data series
                        pct50_line = ax.axvline(
                            x=pct50_ms,
                            linestyle="--",
                            alpha=0.8,
                            color=color,
                            linewidth=1.2,
                            label=(
                                f"{_latency_hist_concurrency_label(io_size, concurrency)} "
                                f"50%: {pct50_formatted}ms"
                            ),
                        )
                        percentile_lines[combo_key]["50%"] = (
                            pct50_line,
                            pct50_formatted,
                        )

                        # Add text label at 20% of the plot height
                        label_y = (
                            global_min_count
                            * (global_max_count / global_min_count) ** 0.2
                        )
                        ax.text(
                            pct50_ms,
                            label_y,
                            "50%",
                            rotation=90,
                            verticalalignment="bottom",
                            horizontalalignment="right",
                            fontsize=7,
                            color=color,
                            fontweight="bold",
                        )

                        # 99% percentile
                        pct99_ms = metric.lat_pct_99 * 1000  # Convert to ms
                        # Format label value
                        if pct99_ms < 0.1:
                            pct99_formatted = f"{pct99_ms:.3f}"
                        elif pct99_ms < 1:
                            pct99_formatted = f"{pct99_ms:.2f}"
                        else:
                            pct99_formatted = f"{pct99_ms:.1f}"

                        # Draw 99% line with same color as data series
                        pct99_line = ax.axvline(
                            x=pct99_ms,
                            linestyle=":",
                            alpha=0.8,
                            color=color,
                            linewidth=1.5,
                            label=(
                                f"{_latency_hist_concurrency_label(io_size, concurrency)} "
                                f"99%: {pct99_formatted}ms"
                            ),
                        )
                        percentile_lines[combo_key]["99%"] = (
                            pct99_line,
                            pct99_formatted,
                        )

                        # Add text label at 30% of the plot height
                        label_y = (
                            global_min_count
                            * (global_max_count / global_min_count) ** 0.3
                        )
                        ax.text(
                            pct99_ms,
                            label_y,
                            "99%",
                            rotation=90,
                            verticalalignment="bottom",
                            horizontalalignment="right",
                            fontsize=7,
                            color=color,
                            fontweight="bold",
                        )

                # Only fill for the first few plots to avoid clutter
                if len(series_lines) <= 3:  # Limit to 3 fills regardless of order
                    ax.fill_between(x, y, alpha=0.2, color=color)

        # Set y-axis to log scale
        ax.set_yscale("log")

        # Set x-axis to log scale
        ax.set_xscale("log")

        # Force the x-axis limits to exactly match our calculated min/max
        ax.set_xlim(global_min_latency, global_max_latency)

        # Set y-axis limits
        ax.set_ylim(global_min_count, global_max_count)

        # Add custom ticks for percentiles under the x-axis
        # Get log-scaled ticks within our actual data range
        log_min = np.log10(global_min_latency)
        log_max = np.log10(global_max_latency)

        # Generate evenly spaced ticks in log space, but only within our data range
        log_steps = np.arange(np.floor(log_min), np.ceil(log_max) + 1)
        default_ticks = 10**log_steps

        # Filter to only include ticks within our range
        default_ticks = [
            tick
            for tick in default_ticks
            if global_min_latency <= tick <= global_max_latency
        ]

        default_ticklabels = [
            f"{tick:.1f}" if tick < 1000 else f"{tick:.0f}" for tick in default_ticks
        ]

        # Apply default ticks
        ax.set_xticks(default_ticks)
        ax.set_xticklabels(default_ticklabels, rotation=45, ha="right", fontsize=8)

        # Make sure the x-axis limits are enforced after all tick adjustments
        ax.set_xlim(global_min_latency, global_max_latency)

        # Add labels and title
        ax.set_ylabel("Count")
        ax.yaxis.set_major_formatter(FuncFormatter(_format_tick_with_commas))
        if i == num_plots - 1:  # Only add x-label on bottom subplot
            ax.set_xlabel("Latency (ms)")
        value_label = f'{value} {metadata["x_label"]}'
        ax.set_title(f"{operation} - {value_label}")

        # Create a custom legend with consistent ordering
        # First collect all lines in desired order
        legend_handles = []
        legend_labels = []

        # Add (IO size, concurrency) combos first in sorted order
        for io_size, concurrency in sorted_series_keys:
            combo_key = (io_size, concurrency)
            if combo_key in series_lines:
                legend_handles.append(series_lines[combo_key])
                legend_labels.append(
                    _latency_hist_concurrency_label(io_size, concurrency)
                )

                # Add percentile lines for this (IO size, concurrency) combo
                if combo_key in percentile_lines:
                    # Add 50% line for this combo
                    if "50%" in percentile_lines[combo_key]:
                        pct_line, formatted_value = percentile_lines[combo_key]["50%"]
                        legend_handles.append(pct_line)
                        legend_labels.append(
                            f"{_latency_hist_concurrency_label(io_size, concurrency)} "
                            f"50%: {formatted_value}ms"
                        )

                    # Add 99% line for this combo
                    if "99%" in percentile_lines[combo_key]:
                        pct_line, formatted_value = percentile_lines[combo_key]["99%"]
                        legend_handles.append(pct_line)
                        legend_labels.append(
                            f"{_latency_hist_concurrency_label(io_size, concurrency)} "
                            f"99%: {formatted_value}ms"
                        )

        # Add the custom legend (multi-column when many entries)
        ax.legend(
            legend_handles,
            legend_labels,
            loc="upper right",
            fontsize=7,
            ncol=legend_ncol,
        )

        # Add grid for better readability
        ax.grid(True, alpha=0.3)

    # Do a final check on all subplots to ensure they have the correct x-axis limits
    for ax in axes:
        ax.set_xlim(global_min_latency, global_max_latency)

    # Save figure - we're using constrained_layout so no need for tight_layout
    plt.savefig(
        os.path.join(
            output_dir,
            plot_filename(
                metadata["sn_or_mn"],
                operation,
                annotated_size_group["group_name"],
                metadata["dio_or_bio"],
                "latency-hist",
                metadata["datestamps"],
            ),
        ),
        bbox_inches="tight",
        dpi=150,  # Increase DPI for better resolution
        pil_kwargs=PNG_SAVE_OPTIONS,
    )
    plt.close()


# Helper function to get size in bytes
def get_size_in_bytes(size_str: str, operation: str) -> int:
    """Convert size string to bytes, handling split sizes and random IO prefix.

    Args:
        size_str: Size string (e.g., "4K", "r4K", "1M,4K", "r1M,r4K")
        operation: Operation type (READ or WRITE) - used for split sizes

    Returns:
        Size in bytes
    """
    # Handle split sizes (e.g., "1M,4K" or "r1M,r4K")
    if "," in size_str:
        size_parts = size_str.split(",")
        if operation == "WRITE":
            size_str = size_parts[0]
        else:
            size_str = size_parts[1]

    # Strip leading 'r' prefix if present (indicates random IO)
    size_str = size_str.lstrip("r")

    size_map = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    match = re.match(r"(\d+)([KMGTkmgt])", size_str)
    if match:
        num, unit = match.groups()
        return int(num) * size_map.get(unit.upper(), 1)
    return 0


def iosize_sorter(iosize: str, operation: str) -> tuple[int, int]:
    """Sort key function for IO size strings by their byte values,
       for READ and WRITE operations, breaking ties by length of iosize.

    Args:
        iosize: IO size string; may be a single size or a split size
        operation: Operation type (READ or WRITE)

    Returns:
        Tuple of (byte value, length of iosize)
    """
    return (get_size_in_bytes(iosize, operation), len(iosize))


def categorize_sizes(sizes, operation):
    """Group IO sizes into clusters based on their byte values.

    Sizes that are within 1 order of magnitude of each other are grouped together.
    For example, 4K-8K (2x) stay together, but 64K and 1M (16x) split into
    separate groups representing different performance tiers (IOPS vs throughput).

    Args:
        sizes: Collection of IO size strings
        operation: Operation type (READ or WRITE)

    Returns:
        List of clusters, where each cluster is a list of IO size strings
    """
    size_to_bytes = {}

    for size in sizes:
        size_to_bytes[size] = get_size_in_bytes(size, operation)

    if not size_to_bytes:
        return []

    sorted_sizes = sorted(sizes, key=partial(iosize_sorter, operation=operation))

    clusters = []
    current_cluster = [sorted_sizes[0]]
    current_min = size_to_bytes[sorted_sizes[0]]

    for size in sorted_sizes[1:]:
        bytes_value = size_to_bytes[size]
        if bytes_value > current_min * 10:
            clusters.append(current_cluster)
            current_cluster = [size]
            current_min = bytes_value
        else:
            current_cluster.append(size)

    # Add the last cluster if not empty
    if current_cluster:
        clusters.append(current_cluster)

    return clusters


def _annotated_size_group_for_size_group(
    size_group: List[str],
    metrics_list: List[ElbenchoMetrics],
    is_multi_node: bool,
    operation: str,
) -> AnnotatedSizeGroup:
    """Build one annotated size-group bucket (plot/report unit)."""
    if len(size_group) == 1:
        group_name = size_group[0]
    else:
        min_size = min(size_group, key=partial(iosize_sorter, operation=operation))
        max_size = max(size_group, key=partial(iosize_sorter, operation=operation))
        group_name = f"{min_size}-to-{max_size}"

    def _sort_key(m: ElbenchoMetrics) -> Tuple[int, int]:
        if is_multi_node:
            return (m.nodes, m.io_depth)
        return (m.threads, m.io_depth)

    return {
        "size_group": size_group,
        "group_name": group_name,
        "metrics_by_size": {
            size: sorted(
                [m for m in metrics_list if m.io_size == size],
                key=_sort_key,
            )
            for size in size_group
        },
    }


def cluster_metrics_for_reporting(
    metrics: List[ElbenchoMetrics],
) -> ClusteredAnnotatedSizeGroups:
    # Cluster metrics like this:
    # by is_multi_node
    #   by operation
    #     by direct/buffered io
    #       by size group

    clustered_metrics = defaultdict(partial(defaultdict, partial(defaultdict, list)))
    annotated_size_groups = defaultdict(
        partial(defaultdict, partial(defaultdict, list))
    )

    for metric in metrics:
        clustered_metrics[metric.is_multi_node][metric.operation][
            metric.direct_io
        ].append(metric)

    for is_multi_node, by_mn in clustered_metrics.items():
        for operation, by_op in by_mn.items():
            for direct_io, metrics_list in by_op.items():
                all_sizes = {m.io_size for m in metrics_list}
                size_groups = categorize_sizes(all_sizes, operation)

                for size_group in size_groups:
                    annotated_size_group = _annotated_size_group_for_size_group(
                        size_group, metrics_list, is_multi_node, operation
                    )
                    annotated_size_groups[is_multi_node][operation][direct_io].append(
                        annotated_size_group
                    )
    return annotated_size_groups


# pylint: disable=too-many-positional-arguments
def plot_filename(
    sn_or_mn: str,
    operation: str,
    group_name: str,
    io_mode_suffix: str,
    img_type: str,
    datestamps: Set[str],
) -> str:
    prefix = (
        f"elbencho-{sn_or_mn}-{operation}-{group_name}-{io_mode_suffix}-" f"{img_type}-"
    )
    stamp = join_datestamps_for_filename(datestamps, prefix=prefix)
    return f"{prefix}{stamp}.png"


def metrics_metadata(
    is_multi_node: bool,
    direct_io: int,
    random_io: int,
    metrics: Iterable[ElbenchoMetrics],
) -> Dict[str, Any]:
    if is_multi_node:
        sn_or_mn_str = "Multi-Node"
        sn_or_mn = "mn"
    else:
        sn_or_mn_str = "Single-Node"
        sn_or_mn = "sn"

    # Determine IO mode (DirectIO or BufferedIO)
    io_mode_str = "DirectIO" if direct_io else "BufferedIO"

    # Determine IO order (Random or Sequential)
    io_order = "Rand" if random_io else "Seq"

    datestamps = set()
    x_values = set()
    for m in metrics:
        datestamps.add(m.datestamp)
        x_values.add(m.nodes if is_multi_node else m.threads)

    return {
        "sn_or_mn_str": sn_or_mn_str,
        "sn_or_mn": sn_or_mn,
        "dio_or_bio": "dio" if direct_io else "bio",
        "io_mode_str": io_mode_str,
        "io_order": io_order,
        "datestamps": datestamps,
        "x_values": sorted(x_values),
    }


def plot_metadata(
    is_multi_node: bool,
    direct_io: int,
    random_io: int,
    annotated_size_group: AnnotatedSizeGroup,
) -> PlotMetadata:
    metadata = metrics_metadata(
        is_multi_node,
        direct_io,
        random_io,
        chain.from_iterable(annotated_size_group["metrics_by_size"].values()),
    )

    # Calculate unique (io_size, thread_count * io_depth) combinations for color allocation
    # For multi-node: each (io_size, thread_count, io_depth) gets its own series
    # For single-node: each (io_size, io_depth) gets its own series
    # We want to color by (io_size, threads*io_depth) so that different combinations
    # that produce the same "total depth" can share a color
    unique_color_keys = set()
    for size_metrics in annotated_size_group["metrics_by_size"].values():
        for metric in size_metrics:
            if is_multi_node:
                # For multi-node: color key is (io_size, thread_count * io_depth)
                color_key = (metric.io_size, metric.threads * metric.io_depth)
            else:
                # For single-node: color key is (io_size, io_depth)
                # (since thread_count varies along x-axis, not as separate series)
                color_key = (metric.io_size, metric.io_depth)
            unique_color_keys.add(color_key)

    num_colors_needed = len(unique_color_keys)

    # Choose appropriate colormap based on number of colors needed
    # Use colorblind-friendly palettes: tableau-colorblind10 for categorical,
    # cividis for continuous data
    if num_colors_needed <= 10:
        # Use tableau-colorblind10 colors (explicitly designed for colorblind accessibility)
        # These are the 10 colors from Tableau's colorblind-safe palette
        with plt.style.context("tableau-colorblind10"):
            colorblind_colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
        # Extract only the number of colors we need
        metadata["colors"] = [colorblind_colors[i] for i in range(num_colors_needed)]
    elif num_colors_needed <= 20:
        # Use tab20 for 11-20 colors (categorical, though not optimal for colorblindness)
        # Note: No colorblind-friendly categorical palette exists for >10 colors
        metadata["colors"] = plt.get_cmap("tab20")(np.linspace(0, 1, num_colors_needed))
    else:
        # Use cividis for many colors (perceptually uniform, colorblind-friendly)
        metadata["colors"] = plt.get_cmap("cividis")(
            np.linspace(0, 1, num_colors_needed)
        )

    metadata["markers"] = ["o", "^", "s", "D", "v", "<", ">", "p", "h", "8", "X", "P"]
    metadata["x_label"] = "Node Count" if is_multi_node else "Thread Count"
    return cast(PlotMetadata, metadata)


def _prepare_metrics_groups(
    annotated_size_group: AnnotatedSizeGroup,
    is_multi_node: bool,
    operation: str,
) -> Tuple[List[tuple], Dict[tuple, List[ElbenchoMetrics]]]:
    """
    Prepare metric groups for plotting.

    Args:
        annotated_size_group: The annotated size group containing metrics
        is_multi_node: Whether this is a multi-node run
        operation: Operation type (READ or WRITE)

    Returns:
        Tuple of:
        - sorted_keys: List of (size, thread_count, io_depth) or (size, io_depth) tuples
        - metrics_by_group: Dict mapping keys to list of metrics
    """
    # Create a new dictionary to group metrics
    # For multi-node: group by (io_size, thread_count, io_depth) - line varies by node count
    # For single-node: group by (io_size, io_depth) - line varies by thread count
    if is_multi_node:
        metrics_by_group = defaultdict(list)
        # Group metrics by (io_size, thread_count, io_depth) tuples for multi-node
        for size, size_metrics in annotated_size_group["metrics_by_size"].items():
            for metric in size_metrics:
                thread_count = metric.threads
                io_depth = metric.io_depth
                key = (size, thread_count, io_depth)
                metrics_by_group[key].append(metric)

        # Sort the keys for consistent ordering - first by io_size, then by thread_count, then by io_depth
        sorted_keys = sorted(
            metrics_by_group.keys(),
            key=lambda x: (iosize_sorter(x[0], operation), x[1], x[2]),
        )
    else:
        metrics_by_group = defaultdict(list)
        # Group metrics by (io_size, io_depth) for single-node
        for size, size_metrics in annotated_size_group["metrics_by_size"].items():
            for metric in size_metrics:
                io_depth = metric.io_depth
                key = (size, io_depth)
                metrics_by_group[key].append(metric)

        # Sort the keys for consistent ordering by io_size then io_depth
        sorted_keys = sorted(
            metrics_by_group.keys(),
            key=lambda x: (iosize_sorter(x[0], operation), x[1]),
        )

    return sorted_keys, metrics_by_group


def _create_legend_label(
    key: tuple,
    is_multi_node: bool,
    metric_type: str,
) -> str:
    """
    Create legend label for a given metric type.

    Args:
        key: (size, thread_count, io_depth) for MN or (size, io_depth) for SN
        is_multi_node: Whether this is multi-node
        metric_type: Type of metric ("IOPS", "BW", "Lat")

    Returns:
        Formatted label string
    """
    if is_multi_node:
        size, thread_count, io_depth = key
        return f"{size}, {thread_count}t, {io_depth}d {metric_type}"
    else:
        size, io_depth = key
        return f"{size}, {io_depth}d {metric_type}"


RESULT_EXT_RE = r"\.(csv|json|out)$"

# Metric configuration for different plot types
METRIC_CONFIGS = {
    "iops": {
        "ylabel": "IOPS",
        "extractor": lambda m: m.iops,
        "label_suffix": "IOPS",
        "linestyle": "-",
        "linewidth": 1,
        "markersize": 8,
    },
    "bw": {
        "ylabel": "Throughput (GB/s)",
        "extractor": lambda m: mb_s_to_gb_s(m.throughput_mb_s),
        "label_suffix": "BW",
        "linestyle": "-",
        "linewidth": 1,
        "markersize": 8,
    },
    "latency": {
        "ylabel": "Average Latency (ms)",
        "extractor": lambda m: m.avg_lat_sec * 1000,
        "label_suffix": "Lat",
        "linestyle": "--",
        "linewidth": 1,
        "markersize": 6,
    },
}


def _generate_plot_title(
    metadata: PlotMetadata,
    operation: str,
    group_name: str,
    metrics_in_plot: List[str],
) -> str:
    """Generate plot title based on metrics being plotted."""
    if len(metrics_in_plot) == 1:
        # Single metric titles
        metric_titles = {
            "iops": "IOPS",
            "bw": "Throughput",
            "latency": "Latency",
        }
        metric_title = metric_titles[metrics_in_plot[0]]
    else:
        # Dual-axis titles
        if "iops" in metrics_in_plot:
            metric_title = "IOPS & Latency"
        else:
            metric_title = "Throughput & Latency"

    return (
        f"{metadata['sn_or_mn_str']} {operation} "
        f"({group_name}) "
        f"{metadata['io_order']} "
        f"{metadata['io_mode_str']} "
        f"{metric_title} vs. {metadata['x_label']}"
    )


def _plot_color_key_from_group_key(key: tuple, is_multi_node: bool) -> tuple:
    """Color-grouping key: (io_size, threads*io_depth) for MN, (io_size, io_depth) for SN."""
    if is_multi_node:
        size, thread_count, io_depth = key
        return (size, thread_count * io_depth)
    size, io_depth = key
    return (size, io_depth)


def _x_data_for_grouped_metrics(
    grouped_metrics: List[ElbenchoMetrics], is_multi_node: bool
) -> List[int]:
    """X-axis values: node counts (MN) or thread counts (SN)."""
    if is_multi_node:
        return [m.nodes for m in grouped_metrics]
    return [m.threads for m in grouped_metrics]


def _plot_build_color_key_to_index(
    sorted_keys: List[tuple], is_multi_node: bool
) -> Dict[tuple, int]:
    """Stable color index per color key across sorted_keys order."""
    color_key_to_index: Dict[tuple, int] = {}
    next_color_index = 0
    for key in sorted_keys:
        color_key = _plot_color_key_from_group_key(key, is_multi_node)
        if color_key not in color_key_to_index:
            color_key_to_index[color_key] = next_color_index
            next_color_index += 1
    return color_key_to_index


def _finalize_single_performance_plot(
    ax1: Any,
    ax2: Optional[Any],
    metadata: PlotMetadata,
    operation: str,
    group_name: str,
    metrics_in_plot: List[str],
    all_lines: List[Any],
    all_labels: List[str],
    output_dir: str,
    filename_suffix: str,
    is_multi_node: bool,
) -> None:
    """Apply labels, legend, limits, and save for a performance line plot."""
    ax1.set_xlabel(metadata["x_label"])
    ax1.set_ylabel(METRIC_CONFIGS[metrics_in_plot[0]]["ylabel"])
    ax1.yaxis.set_major_formatter(FuncFormatter(_format_tick_with_commas))
    if ax2:
        ax2.set_ylabel(METRIC_CONFIGS[metrics_in_plot[1]]["ylabel"])
        ax2.yaxis.set_major_formatter(FuncFormatter(_format_tick_with_commas))
    ax1.set_xticks(metadata["x_values"])

    title = _generate_plot_title(metadata, operation, group_name, metrics_in_plot)
    ax1.set_title(title)

    if is_multi_node:
        if len(all_lines) > 8:
            ax1.legend(
                all_lines,
                all_labels,
                loc=LEGEND_LOC_LOWER_RIGHT,
                fontsize="small",
            )
        else:
            ax1.legend(all_lines, all_labels, loc=LEGEND_LOC_LOWER_RIGHT)
    elif len(all_lines) > 8:
        ax1.legend(
            all_lines,
            all_labels,
            loc=LEGEND_LOC_CENTER_LEFT,
            bbox_to_anchor=(1.15, 0.5),
            fontsize="small",
        )
    else:
        ax1.legend(
            all_lines,
            all_labels,
            loc=LEGEND_LOC_CENTER_LEFT,
            bbox_to_anchor=(1.05, 0.5),
        )

    ax1.set_ylim(0, None)
    if ax2:
        ax2.set_ylim(0, None)

    plt.tight_layout()
    plt.savefig(
        os.path.join(
            output_dir,
            plot_filename(
                metadata["sn_or_mn"],
                operation,
                group_name,
                metadata["dio_or_bio"],
                filename_suffix,
                metadata["datestamps"],
            ),
        ),
        bbox_inches="tight",
        pil_kwargs=PNG_SAVE_OPTIONS,
    )
    plt.close()


def _generate_single_plot(
    plot_config: Dict[str, Any],
    sorted_keys: List[tuple],
    metrics_by_group: Dict[tuple, List[ElbenchoMetrics]],
    metadata: PlotMetadata,
    annotated_size_group: AnnotatedSizeGroup,
    output_dir: str,
    is_multi_node: bool,
    operation: str,
) -> None:
    """Generate a single plot (either dual-axis or single-axis) based on configuration."""
    metrics_in_plot = plot_config["metrics"]
    filename_suffix = plot_config["filename_suffix"]

    # Create figure
    plt.figure(figsize=(12, 8))
    ax1 = plt.gca()
    ax2 = ax1.twinx() if len(metrics_in_plot) == 2 else None

    # Lists for collecting lines and labels for legend
    all_lines = []
    all_labels = []

    color_key_to_index = _plot_build_color_key_to_index(sorted_keys, is_multi_node)

    # Process each group
    for i, key in enumerate(sorted_keys):
        color_key = _plot_color_key_from_group_key(key, is_multi_node)

        # Get the metrics for this key
        grouped_metrics = metrics_by_group[key]

        # Sort by nodes/threads to ensure proper ordering
        grouped_metrics.sort(key=lambda m: m.nodes if is_multi_node else m.threads)

        x_data = _x_data_for_grouped_metrics(grouped_metrics, is_multi_node)

        # Skip if we don't have enough data
        if not x_data or len(x_data) < 2:
            continue

        # Select color and marker using the pre-computed mapping
        color_index = color_key_to_index[color_key]
        color = metadata["colors"][color_index]
        markers = metadata["markers"]
        marker = markers[i % len(markers)]

        # Plot each metric in the configuration
        for metric_idx, metric_name in enumerate(metrics_in_plot):
            config = METRIC_CONFIGS[metric_name]

            # Extract y data
            y_data = [config["extractor"](m) for m in grouped_metrics]

            # Create label
            label = _create_legend_label(key, is_multi_node, config["label_suffix"])

            # Determine which axis to use (ax2 exists only for dual-metric plots)
            if metric_idx == 0:
                plot_ax = ax1
            else:
                assert ax2 is not None
                plot_ax = ax2

            # Plot the data
            line = plot_ax.plot(
                x_data,
                y_data,
                f"{config['linestyle']}{marker}",
                color=color,
                label=label,
                linewidth=config["linewidth"],
                markersize=config["markersize"],
            )[0]

            all_lines.append(line)
            all_labels.append(label)

    _finalize_single_performance_plot(
        ax1,
        ax2,
        metadata,
        operation,
        annotated_size_group["group_name"],
        metrics_in_plot,
        all_lines,
        all_labels,
        output_dir,
        filename_suffix,
        is_multi_node,
    )


def plot_performance_metrics(
    annotated_size_group: AnnotatedSizeGroup,
    output_dir: str,
    is_multi_node: bool,
    operation: str,
    direct_io: int,
    random_io: int,
    no_dual_y_axis: bool = False,
) -> None:
    """
    Generate performance metric plots.

    Behavior:
    - If no_dual_y_axis=False (default): Generate 2 dual-axis plots
      * "iops-latency" plot
      * "bw-latency" plot
    - If no_dual_y_axis=True: Generate 3 single-axis plots
      * "iops" plot
      * "bw" plot
      * "latency" plot

    Args:
        annotated_size_group: The annotated size group containing metrics
        output_dir: Directory to save plots
        is_multi_node: Whether this is a multi-node run
        operation: Operation type (READ or WRITE)
        direct_io: Whether this is a direct IO run
        random_io: Whether this is a random IO run
        no_dual_y_axis: If True, generate 3 single-axis plots instead of 2 dual-axis plots
    """
    metadata = plot_metadata(is_multi_node, direct_io, random_io, annotated_size_group)
    sorted_keys, metrics_by_group = _prepare_metrics_groups(
        annotated_size_group, is_multi_node, operation
    )

    # Determine which plots to generate
    if no_dual_y_axis:
        # Generate 3 single-axis plots
        plots_to_generate = [
            {"metrics": ["iops"], "filename_suffix": "iops"},
            {"metrics": ["bw"], "filename_suffix": "bw"},
            {"metrics": ["latency"], "filename_suffix": "latency"},
        ]
    else:
        # Generate 2 dual-axis plots
        plots_to_generate = [
            {"metrics": ["iops", "latency"], "filename_suffix": "iops-latency"},
            {"metrics": ["bw", "latency"], "filename_suffix": "bw-latency"},
        ]

    # Generate each configured plot
    for plot_config in plots_to_generate:
        _generate_single_plot(
            plot_config=plot_config,
            sorted_keys=sorted_keys,
            metrics_by_group=metrics_by_group,
            metadata=metadata,
            annotated_size_group=annotated_size_group,
            output_dir=output_dir,
            is_multi_node=is_multi_node,
            operation=operation,
        )


def _scale_efficiency(throughput_per_unit: List[float]) -> List[float]:
    """Return relative efficiency, including a defined all-zero result."""
    maximum = max(throughput_per_unit)
    if maximum <= 0:
        return [0.0] * len(throughput_per_unit)
    return [value / maximum * 100 for value in throughput_per_unit]


def plot_throughput_scale_efficiency(
    annotated_size_group: AnnotatedSizeGroup,
    output_dir: str,
    is_multi_node: bool,
    operation: str,
    direct_io: int,
    random_io: int,
) -> None:
    metadata = plot_metadata(is_multi_node, direct_io, random_io, annotated_size_group)

    plt.figure(figsize=(12, 8))
    ax = plt.gca()

    # Create a new dictionary to group metrics
    # For multi-node: group by (io_size, thread_count, io_depth) - line varies by node count
    # For single-node: group by (io_size, io_depth) - line varies by thread count
    if is_multi_node:
        metrics_by_group = defaultdict(list)
        # Group metrics by (io_size, thread_count, io_depth) tuples for multi-node
        for size, size_metrics in annotated_size_group["metrics_by_size"].items():
            for metric in size_metrics:
                thread_count = metric.threads
                io_depth = metric.io_depth
                key = (size, thread_count, io_depth)
                metrics_by_group[key].append(metric)

        # Sort the keys for consistent ordering - first by io_size, then by thread_count, then by io_depth
        sorted_keys = sorted(
            metrics_by_group.keys(),
            key=lambda x: (iosize_sorter(x[0], operation), x[1], x[2]),
        )
    else:
        metrics_by_group = defaultdict(list)
        # Group metrics by (io_size, io_depth) for single-node
        for size, size_metrics in annotated_size_group["metrics_by_size"].items():
            for metric in size_metrics:
                io_depth = metric.io_depth
                key = (size, io_depth)
                metrics_by_group[key].append(metric)

        # Sort the keys for consistent ordering by io_size then io_depth
        sorted_keys = sorted(
            metrics_by_group.keys(),
            key=lambda x: (iosize_sorter(x[0], operation), x[1]),
        )

    # Build a mapping from color_key to color_index BEFORE the loop
    # This ensures that the same color_key always gets the same color,
    # even if it appears multiple times in non-contiguous positions
    color_key_to_index = {}
    next_color_index = 0
    for key in sorted_keys:
        if is_multi_node:
            size, thread_count, io_depth = key
            color_key = (size, thread_count * io_depth)
        else:
            size, io_depth = key
            color_key = (size, io_depth)

        if color_key not in color_key_to_index:
            color_key_to_index[color_key] = next_color_index
            next_color_index += 1

    # Process each group (multi-node: (io_size, thread_count, io_depth), single-node: (io_size, io_depth))
    for i, key in enumerate(sorted_keys):
        if is_multi_node:
            size, thread_count, io_depth = key
            # Color key based on (io_size, thread_count * io_depth)
            color_key = (size, thread_count * io_depth)

            # Get the metrics for this (io_size, thread_count, io_depth) tuple
            grouped_metrics = metrics_by_group[key]

            # Create the legend label with io_size, thread_count, and io_depth
            label = f"{size}, {thread_count}t, {io_depth}d"
        else:
            size, io_depth = key
            # Color key based on (io_size, io_depth)
            color_key = (size, io_depth)

            # Get the metrics for this (io_size, io_depth) tuple
            grouped_metrics = metrics_by_group[key]

            # Create the legend label with io_size and io_depth
            label = f"{size}, {io_depth}d"

        # Sort by nodes/threads to ensure proper ordering
        grouped_metrics.sort(key=lambda m: m.nodes if is_multi_node else m.threads)

        # Extract x and y values
        if is_multi_node:
            x_data = [m.nodes for m in grouped_metrics]
        else:
            x_data = [m.threads for m in grouped_metrics]

        bw = [mb_s_to_gb_s(m.throughput_mb_s) for m in grouped_metrics]

        # Skip if we don't have enough data
        if not x_data or not bw or len(x_data) < 2:
            continue

        # Calculate throughput per unit (node/thread) for each data point
        bw_per_unit = [bw_val / x_val for bw_val, x_val in zip(bw, x_data)]

        # Calculate efficiency values relative to the maximum throughput per unit
        # Formula: (bw_per_unit / max_bw_per_unit) * 100
        efficiency = _scale_efficiency(bw_per_unit)

        # Select color and marker using the pre-computed mapping
        color_index = color_key_to_index[color_key]
        color = metadata["colors"][color_index]
        markers = metadata["markers"]
        marker = markers[i % len(markers)]

        # Plot efficiency
        ax.plot(
            x_data, efficiency, f"-{marker}", color=color, label=label, markersize=8
        )

    # Set labels and title
    ax.set_xlabel(metadata["x_label"])
    ax.set_ylabel("Scaling Efficiency (%)")
    ax.yaxis.set_major_formatter(FuncFormatter(_format_tick_with_commas))
    ax.set_xticks(metadata["x_values"])

    # Set y-axis to start from 0 and up to a bit more than 100% to show ideal scaling
    ax.set_ylim(0, max(105, ax.get_ylim()[1]))

    # Add a horizontal line at 100% to indicate perfect scaling
    ax.axhline(y=100, linestyle="--", color="gray", alpha=0.7, label="Perfect Scaling")

    ax.set_title(
        f'{metadata["sn_or_mn_str"]} {operation} '
        f'({annotated_size_group["group_name"]}) '
        f'{metadata["io_order"]} '
        f'{metadata["io_mode_str"]} '
        f'Throughput Scale Efficiency vs. {metadata["x_label"]}'
    )

    # Add legend with a good location based on number of items
    legend_items = len(sorted_keys) + 1  # +1 for the "Perfect Scaling" line
    if legend_items > 6:
        # Use an outside legend for many items
        ax.legend(
            loc=LEGEND_LOC_CENTER_LEFT,
            bbox_to_anchor=(1.02, 0.5),
            fontsize="small",
        )
    else:
        # Use an inside legend for fewer items
        ax.legend(loc="best")

    # Set grid for better readability
    ax.grid(True, alpha=0.3)

    # Save plot
    plt.tight_layout()
    plt.savefig(
        os.path.join(
            output_dir,
            plot_filename(
                metadata["sn_or_mn"],
                operation,
                annotated_size_group["group_name"],
                metadata["dio_or_bio"],
                "bw-efficiency",
                metadata["datestamps"],
            ),
        ),
        bbox_inches="tight",
        pil_kwargs=PNG_SAVE_OPTIONS,
    )
    plt.close()


def _plot_all_charts_for_annotated_size_group(
    annotated_size_group: AnnotatedSizeGroup,
    output_dir: str,
    is_multi_node: bool,
    operation: str,
    direct_io: int,
    no_dual_y_axis: bool,
) -> None:
    """Generate performance, throughput-efficiency, and latency-histogram plots for one group."""
    first_metrics = next(iter(annotated_size_group["metrics_by_size"].values()))
    random_io = first_metrics[0].random_io

    plot_performance_metrics(
        annotated_size_group,
        output_dir,
        is_multi_node,
        operation,
        direct_io,
        random_io,
        no_dual_y_axis,
    )

    if is_multi_node:
        plot_throughput_scale_efficiency(
            annotated_size_group,
            output_dir,
            is_multi_node,
            operation,
            direct_io,
            random_io,
        )

    plot_latency_histograms(
        annotated_size_group,
        output_dir,
        is_multi_node,
        operation,
        direct_io,
        random_io,
    )


def plot_metrics(
    metrics: List[ElbenchoMetrics],
    output_dir: str,
    no_dual_y_axis: bool = False,
) -> None:
    """Generate throughput and latency plots.

    Args:
        metrics: List of ElbenchoMetrics objects to plot
        output_dir: Directory to save plots
        no_dual_y_axis: If True, generate separate single-axis plots instead of dual y-axis plots
    """
    if not metrics:
        eprint("No metrics to plot")
        return

    clustered_metrics = cluster_metrics_for_reporting(metrics)

    for is_multi_node, by_mn in clustered_metrics.items():
        for operation, by_op in by_mn.items():
            for direct_io, annotated_size_groups in by_op.items():
                for annotated_size_group in annotated_size_groups:
                    _plot_all_charts_for_annotated_size_group(
                        annotated_size_group,
                        output_dir,
                        is_multi_node,
                        operation,
                        direct_io,
                        no_dual_y_axis,
                    )


# Helper function to format latency values with significant digits and decimal alignment
def format_with_sig_figs(value: float, sig_figs: int = 3) -> str:
    """Format a number with a specific number of significant figures.

    Args:
        value: The value to format
        sig_figs: Number of significant figures (default=3)

    Returns:
        Formatted string with appropriate significant figures, preserving
        trailing zeros when needed for significant digits
    """
    if value == 0:
        return "0"  # Just return "0" instead of "0.000"

    # For very small values, use more decimal places
    if value < 0.01:
        # Use scientific notation first to get significant digits
        sci_format = f"{value:.{sig_figs-1}e}"
        # Convert back to standard notation
        parts = sci_format.split("e")
        exponent = int(parts[1])
        if exponent < 0:
            # For very small numbers, show more decimal places
            return f"{value:.{abs(exponent)+sig_figs-1}f}"

    # For normal-sized values, determine the order of magnitude
    order_of_magnitude = math.floor(math.log10(abs(value)))
    decimal_places = max(0, sig_figs - 1 - order_of_magnitude)

    # Format with calculated decimal places
    formatted = f"{value:.{decimal_places}f}"

    # Don't strip trailing zeros if they're needed for sig figs
    if "." in formatted and decimal_places > 0:
        integer_part, decimal_part = formatted.split(".")
        visible_digits = len(integer_part.lstrip("0"))

        # If we need more digits to hit our significant figures, keep zeros
        if visible_digits < sig_figs:
            needed_decimals = sig_figs - visible_digits
            # Ensure we have exactly the needed decimals (pad with zeros if needed)
            if len(decimal_part) < needed_decimals:
                decimal_part += "0" * (needed_decimals - len(decimal_part))
            else:
                decimal_part = decimal_part[:needed_decimals]

            formatted = f"{integer_part}.{decimal_part}"
        else:
            # If all sig figs are in the integer part, remove decimal entirely
            formatted = integer_part

    return formatted


# Function to align decimal points in a column
def align_decimal_points(values: List[str]) -> List[str]:
    """Align decimal points in a column of values.

    Args:
        values: List of formatted string values

    Returns:
        List of aligned string values with proper decimal alignment
    """
    # Find the maximum number of digits before and after the decimal point
    max_before_decimal = 0
    max_after_decimal = 0

    for val in values:
        if "." in val:
            before, after = val.split(".")
            max_before_decimal = max(max_before_decimal, len(before))
            max_after_decimal = max(max_after_decimal, len(after))

    # Align each value with fixed-width alignment
    aligned_values = []
    for val in values:
        if "." in val:
            before, after = val.split(".")
            # Right-align the part before decimal, left-align the part after decimal
            aligned = (
                f"{before.rjust(max_before_decimal)}.{after.ljust(max_after_decimal)}"
            )
        else:
            # For integer values, right-align and add spaces for where decimal point would be
            aligned = f"{val.rjust(max_before_decimal)}{' ' * (1 + max_after_decimal)}"

        aligned_values.append(aligned)

    return aligned_values


def _workload_identity_terminal_subgroup(
    metric: ElbenchoMetrics,
) -> Tuple[str, str | int]:
    """Subgroup workload id: read-from path if set, else configured file_size_bytes (not treescan)."""
    read_from = (metric.sweep_read_from_path or "").strip()
    if read_from:
        return ("read_from", read_from)
    return ("file_size", metric.file_size_bytes)


def _terminal_table_subgroup_key(metric: ElbenchoMetrics) -> Tuple[Any, ...]:
    """Hashable key for plain-text table buckets (excludes datestamp)."""
    return (
        metric.is_multi_node,
        metric.direct_io,
        metric.random_io,
        metric.io_duration_sec,
        _workload_identity_terminal_subgroup(metric),
    )


def _terminal_table_bucket_sort_key(key: Tuple[Any, ...]) -> Tuple[Any, ...]:
    """Sort order between subgroup buckets: dio before bio, then SN/MN, seq/rand, duration, workload."""
    is_mn, dio, rand_io, dur, (kind, value) = key
    if isinstance(value, str):
        value = natural_key(value)
    return (-dio, is_mn, rand_io, dur, (kind, value))


def _terminal_table_row_sort_key(metric: ElbenchoMetrics) -> Tuple[int, int, int, str]:
    """Row order within a subgroup; datestamp disambiguates merged runs at the same grid point."""
    return (
        metric.nodes,
        metric.io_depth * metric.threads,
        metric.threads,
        metric.datestamp,
    )


def _terminal_table_subgroups(
    op_metrics: List[ElbenchoMetrics],
) -> List[List[ElbenchoMetrics]]:
    """Split metrics into separate terminal tables by sweep-equivalence (not datestamp).

    Buckets share the same multi-node flag, Direct/Buffered IO, Rand/Seq, duration,
    and workload (read-from path if set, else configured file_size_bytes). Treescan
    averages are not used for bucketing.
    """
    buckets: DefaultDict[Tuple[Any, ...], List[ElbenchoMetrics]] = defaultdict(list)
    for m in op_metrics:
        buckets[_terminal_table_subgroup_key(m)].append(m)
    keys_sorted = sorted(buckets.keys(), key=_terminal_table_bucket_sort_key)
    out: List[List[ElbenchoMetrics]] = []
    for key in keys_sorted:
        rows = sorted(buckets[key], key=_terminal_table_row_sort_key)
        out.append(rows)
    return out


def print_terminal_table(
    metrics: List[ElbenchoMetrics],
    live: Optional[Dict[LiveRowKey, LiveFairness]] = None,
) -> None:
    """Print formatted metrics table in terminal text format.

    Args:
        metrics: List of ElbenchoMetrics objects to display
        live: Steady-state analyses by live_row_key, shown under each table
    """
    if not metrics:
        print("No metrics to display")
        return

    # Define table headers with shortened names for better readability
    base_headers = [
        "Nodes",
        "Thrds",
        "IODep",
        "IOPS",
        "AvgBW(GB/s)",
        "Gb/s",
        "MinLat (ms)",
        "AvgLat (ms)",
        "MaxLat (ms)",
        "50% (ms)",
        "75% (ms)",
        "99% (ms)",
    ]

    # Group metrics by IO size; within each size/op, split by sweep-equivalence (not
    # datestamp) so similar runs merge; rows disambiguate merged runs via datestamp order.
    metrics_by_size = {}
    for metric in metrics:
        io_size = metric.io_size
        if io_size not in metrics_by_size:
            metrics_by_size[io_size] = []
        metrics_by_size[io_size].append(metric)

    # Sort IO sizes for consistent ordering based on the write phase value
    io_sizes = sorted(
        metrics_by_size.keys(), key=lambda size: get_size_in_bytes(size, "WRITE")
    )

    # Print each IO size section
    for io_size in io_sizes:
        size_metrics = metrics_by_size[io_size]

        # Split metrics by operation type
        write_metrics = [m for m in size_metrics if m.operation == "WRITE"]
        read_metrics = [m for m in size_metrics if m.operation == "READ"]

        # WRITE operation metrics first, then READ
        for op_label, op_metrics in [("WRITE", write_metrics), ("READ", read_metrics)]:
            if not op_metrics:
                continue

            for sub_metrics in _terminal_table_subgroups(op_metrics):
                # Subgroup buckets are homogeneous; first row is representative.
                is_multi_node = sub_metrics[0].is_multi_node
                direct_io_flag = sub_metrics[0].direct_io
                random_io = sub_metrics[0].random_io
                metadata = metrics_metadata(
                    is_multi_node, direct_io_flag, random_io, sub_metrics
                )
                dur_label = section_duration_label_sec(sub_metrics)
                fs_label = section_file_size_label_bytes(sub_metrics)

                # Print section header in plain text format
                print(
                    f"\n=== IO Size: {io_size} - {fs_label}{op_label} - {metadata['io_order']} - "
                    f"{metadata['io_mode_str']} - {dur_label}"
                    f"{join_datestamps(metadata['datestamps'])} ==="
                )
                print_sweep_auxiliary_lines_for_metrics(sub_metrics)
                print_workload_metadata_for_metrics(sub_metrics)
                print_elbencho_version_line(sub_metrics)

                show_dur = any(
                    _metric_should_show_csv_phase_dur(m) for m in sub_metrics
                )
                table_headers = base_headers + (["Dur", "DurTot"] if show_dur else [])

                # Prepare data rows with raw values
                rows = []

                # Collect columns that need decimal alignment: GB/s + 6 latency columns
                gb_s_col = []
                latency_cols = [
                    [] for _ in range(6)
                ]  # 6 latency columns for regular output

                for metric in sub_metrics:
                    # Convert and format GB/s value
                    gb_s_value = mb_s_to_gb_s(metric.throughput_mb_s)
                    gb_s_fmt = format_gb_s(gb_s_value)
                    gb_s_col.append(gb_s_fmt)

                    # Convert latency values to ms for display
                    min_lat_ms = metric.min_lat_sec * 1000
                    avg_lat_ms = metric.avg_lat_sec * 1000
                    max_lat_ms = metric.max_lat_sec * 1000
                    lat_pct_50_ms = metric.lat_pct_50 * 1000
                    lat_pct_75_ms = metric.lat_pct_75 * 1000
                    lat_pct_99_ms = metric.lat_pct_99 * 1000

                    # Format all values
                    min_lat_fmt = format_with_sig_figs(min_lat_ms)
                    avg_lat_fmt = format_with_sig_figs(avg_lat_ms)
                    max_lat_fmt = format_with_sig_figs(max_lat_ms)
                    lat_pct_50_fmt = format_with_sig_figs(lat_pct_50_ms)
                    lat_pct_75_fmt = format_with_sig_figs(lat_pct_75_ms)
                    lat_pct_99_fmt = format_with_sig_figs(lat_pct_99_ms)

                    # Store formatted latency values for alignment
                    latency_cols[0].append(min_lat_fmt)
                    latency_cols[1].append(avg_lat_fmt)
                    latency_cols[2].append(max_lat_fmt)
                    latency_cols[3].append(lat_pct_50_fmt)
                    latency_cols[4].append(lat_pct_75_fmt)
                    latency_cols[5].append(lat_pct_99_fmt)

                    # Store other non-latency metrics (except GB/s which needs alignment)
                    # Prepare the row data with placeholders for GB/s and latency values
                    base_row = [
                        str(metric.nodes),
                        str(metric.threads),
                        str(metric.io_depth),
                        f"{int(metric.iops):,d}",  # Always use comma formatting for readability
                        None,  # Placeholder for GB/s (will be filled after alignment)
                        f"{metric.throughput_gbps:.2f}",
                    ]

                    # Add placeholders for latency columns
                    row = base_row + [
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ]  # 6 placeholder values for regular output
                    if show_dur:
                        row.append(None)
                        row.append(None)
                    rows.append(row)

                # Align the decimal points in GB/s column
                aligned_gb_s_col = align_decimal_points(gb_s_col)

                # Align the decimal points in latency columns
                aligned_latency_cols = []
                for lat_col in latency_cols:
                    aligned_latency_cols.append(align_decimal_points(lat_col))

                # Calculate column widths
                col_widths = [len(h) for h in table_headers]

                # Update widths for non-aligned columns (excluding GB/s at index 4 and latency at indices 6+)
                for row in rows:
                    for i, val in enumerate(row[:6]):
                        if (
                            val is not None and i != 4
                        ):  # Skip GB/s placeholder at index 4
                            col_widths[i] = max(col_widths[i], len(val))

                # Update width for aligned GB/s column (index 4)
                for val in aligned_gb_s_col:
                    col_widths[4] = max(col_widths[4], len(val))

                # Update widths for aligned latency columns
                for i, aligned_col in enumerate(aligned_latency_cols):
                    col_index = 6 + i  # Latency columns start at index 6
                    if col_index < len(
                        col_widths
                    ):  # Make sure we don't go out of bounds
                        for val in aligned_col:
                            col_widths[col_index] = max(col_widths[col_index], len(val))

                # Apply aligned GB/s values to rows (index 4)
                for row_idx, row in enumerate(rows):
                    row[4] = aligned_gb_s_col[row_idx]

                # Apply aligned latency values to rows
                for row_idx, row in enumerate(rows):
                    for col_idx, aligned_col in enumerate(aligned_latency_cols):
                        row[6 + col_idx] = aligned_col[
                            row_idx
                        ]  # Latency columns start at index 6

                if show_dur:
                    dur_col = len(base_headers)
                    dur_tot_col = dur_col + 1
                    for row_idx, row in enumerate(rows):
                        metric = sub_metrics[row_idx]
                        if _metric_should_show_csv_phase_dur(metric):
                            dur_str = format_dur_xmys_ms(metric.phase_first_duration_ms)
                            dur_tot_str = format_dur_xmys_ms(
                                metric.phase_wall_duration_ms
                            )
                        else:
                            dur_str = ""
                            dur_tot_str = ""
                        row[dur_col] = dur_str
                        row[dur_tot_col] = dur_tot_str
                        col_widths[dur_col] = max(col_widths[dur_col], len(dur_str))
                        col_widths[dur_tot_col] = max(
                            col_widths[dur_tot_col], len(dur_tot_str)
                        )

                # Ensure minimum widths
                min_widths = [
                    5,
                    5,
                    5,
                    8,
                    12,
                    5,
                    10,
                    10,
                    10,
                    7,
                    7,
                    7,
                ]  # 12 columns for regular output
                if show_dur:
                    min_widths.append(3)
                    min_widths.append(6)
                for i, col_width in enumerate(col_widths):
                    if i < len(min_widths):  # Make sure we don't go out of bounds
                        col_widths[i] = max(col_width, min_widths[i])

                # Create format strings for columns
                format_strings = []
                for i in range(len(table_headers)):
                    if i <= 2:  # Left-align text columns (Nodes, Threads, IODep)
                        format_strings.append(f"{{:<{col_widths[i]}}}")
                    else:  # Right-align numeric columns
                        format_strings.append(f"{{:>{col_widths[i]}}}")

                # Join with pipe separator
                row_format = " | ".join(format_strings)

                # Print headers
                print(row_format.format(*table_headers))
                print("-" * (sum(col_widths) + 3 * (len(col_widths) - 1)))

                # Print data rows
                for row in rows:
                    print(row_format.format(*row))
                print_service_spread_table(sub_metrics)
                if live:
                    print_live_fairness_table(sub_metrics, live)

    print("")  # Add blank line at end


def test_parse(base_filename: str) -> None:
    """Test the parse_elbencho_file function on a specific file."""
    # Strip any extension
    base_filename = re.sub(RESULT_EXT_RE, "", base_filename)

    metrics = parse_elbencho_files(base_filename)
    for metric in metrics:
        # Core identification metadata
        print(f"Operation: {metric.operation}")
        print(f"IO Size: {metric.io_size}")
        print(f"Nodes: {metric.nodes}")
        print(f"Threads: {metric.threads}")
        print(f"Datestamp: {metric.datestamp}")

        # Throughput metrics (display all formats)
        print(f"IOPS: {metric.iops:.2f}")
        print(f"Throughput (MiB/s): {metric.throughput_mib_s:.2f}")
        print(f"Throughput (GB/s): {mb_s_to_gb_s(metric.throughput_mb_s):.3f}")
        print(f"Throughput (Gbps): {metric.throughput_gbps:.2f}")

        # Latency metrics (all in ms for easier reading)
        print(f"Min Latency: {metric.min_lat_sec * 1000:.3f} ms")
        print(f"Avg Latency: {metric.avg_lat_sec * 1000:.3f} ms")
        print(f"Max Latency: {metric.max_lat_sec * 1000:.3f} ms")

        # Latency percentiles (all in ms)
        print(f"Lat 1%: {metric.lat_pct_1 * 1000:.3f} ms")
        print(f"Lat 50%: {metric.lat_pct_50 * 1000:.3f} ms")
        print(f"Lat 75%: {metric.lat_pct_75 * 1000:.3f} ms")
        print(f"Lat 99%: {metric.lat_pct_99 * 1000:.3f} ms")

        # IO mode information
        print(
            f"Direct IO: {metric.direct_io} ({'DirectIO' if metric.direct_io == 1 else 'BufferedIO'})"
        )

        # File size information
        if metric.file_size_bytes > 0:
            readable_size = bytes_to_elbencho_size_string(metric.file_size_bytes)
            print(f"File Size: {metric.file_size_bytes} bytes ({readable_size})")
        else:
            print("File Size: Not available")

        # Command information
        if metric.command:
            print(f"Command: {metric.command}")
        else:
            print("Command: Not available")

        # Histogram data
        print(f"Histogram (contains {len(metric.histogram)} entries):")
        if metric.histogram:
            # Only show the first 10 entries if there are many
            items = sorted([(float(k), v) for k, v in metric.histogram.items()])
            display_count = min(10, len(items))
            for bucket, count in items[:display_count]:
                print(f"  {bucket * 1000:.3f} ms: {count}")
            if len(items) > 10:
                print(f"  ... {len(items) - 10} more entries (showing first 10 only)")
        else:
            print("  No histogram data available")
        print()


def parse_benchmark_filename(filename: str) -> Optional[Dict[str, Any]]:
    """Parse an elbencho benchmark filename to extract parameters.

    Args:
        filename: Benchmark filename

    Returns:
        Dictionary with parsed parameters or None if parsing failed
    """
    # Skip files with "elbencho-sweep" prefix as they are not benchmark result files
    if filename.startswith("elbencho-sweep"):
        return None

    # Format: elbencho-<size_string>-c_<node_count>-s_<thread_count>[-d_<io_depth>]_<datestamp>
    # The -d_<io_depth> segment is optional for backward compatibility
    match = re.match(
        r"elbencho-([^-]+)-c_(\d+)-s_(\d+)(?:-d_(\d+))?_(\d{8}Z\d{6})$", filename
    )
    if not match:
        return None

    io_size_str, nodes_str, threads_str, io_depth_str, datestamp = match.groups()

    return {
        "io_size": io_size_str,
        "nodes": int(nodes_str),
        "threads": int(threads_str),
        "io_depth": (
            int(io_depth_str) if io_depth_str else 1
        ),  # Default to 1 for old format
        "datestamp": datestamp,
    }


@dataclass(frozen=True)
class LiveReportOptions:
    """Per-client report controls for one live CSV."""

    shortfall_percent: float
    min_slow_windows: int
    max_timeseries_lines: int
    max_heatmap_rows: int


LIVE_FAIRNESS_HEADING = "Live fairness"
SERVICES_KEY = "_services"
MIB_BYTES = 1024 * 1024
NO_VALUE = "-"


def _size_token_bytes(io_size: str, operation: str) -> Optional[int]:
    """Block size of one phase: write = first token, read = last token."""
    tokens = io_size.split(",")
    token = tokens[0] if operation == "write" else tokens[-1]
    return fs_coordinates.elbencho_size_bytes(token.removeprefix("r"))


def phase_contexts(metrics: Sequence[ElbenchoMetrics]) -> Dict[str, PhaseContext]:
    """Phase contexts of one result base, keyed by lowercase phase name."""
    contexts: Dict[str, PhaseContext] = {}
    for metric in metrics:
        phase = metric.operation.lower()
        latency_us = metric.avg_lat_sec * 1e6
        contexts[phase] = PhaseContext(
            first_ms=metric.time_ms_first,
            last_ms=metric.time_ms_last,
            block_size_bytes=_size_token_bytes(metric.io_size, phase),
            final_avg_latency_us=latency_us if latency_us > 0 else None,
        )
    return contexts


def _live_metrics_key(item: Any) -> Tuple[Any, ...]:
    """Run identity shared by a live CSV and its metrics, directory included."""
    if isinstance(item, LiveFileMetadata):
        directory = os.path.normpath(os.path.dirname(item.path) or ".")
    else:
        directory = item.result_dir
    return (
        directory,
        item.io_size,
        item.nodes,
        item.threads,
        item.io_depth,
        item.datestamp,
    )


def _fmt(value: Optional[float], spec: str) -> str:
    return NO_VALUE if value is None else format(value, spec)


def _jain_text(label: str, steady: LiveFairness, name: str) -> str:
    summary = steady.summary(label)
    p50 = _fmt(summary.jain_p50 if summary else None, ".3f")
    low = _fmt(summary.jain_min if summary else None, ".3f")
    return f"{name} {p50}/{low}"


def _latency_text(steady: LiveFairness) -> str:
    latency = steady.latency
    return (
        f"latency p50 {_fmt(latency.p50_us if latency else None, '.0f')} us, "
        f"p90 {_fmt(latency.p90_us if latency else None, '.0f')} us, "
        f"max/p50 {_fmt(latency.max_over_p50 if latency else None, '.3f')}"
    )


def format_live_fairness_line(stem: str, label: str, steady: LiveFairness) -> str:
    """One report.txt line summarizing a domain's steady-state fairness."""
    window = steady.window
    prefix = f"{stem} {label}:"
    if not window.available:
        line = f"{prefix} steady window unavailable ({window.reason})"
        return f"{line}; {_latency_text(steady)}" if steady.latency else line
    summary_5s = steady.summary(WINDOW_5S)
    counts = steady.class_counts()
    jain = ", ".join(
        _jain_text(window_label, steady, name)
        for window_label, name in (
            (WINDOW_INTERVAL, "interval"),
            (WINDOW_5S, "5 s"),
            (WINDOW_30S, "30 s"),
        )
    )
    return (
        f"{prefix} steady {_fmt(window.start_ms / 1000, '.1f')}-"
        f"{_fmt(window.end_ms / 1000, '.1f')} s; Jain p50/min {jain}; "
        "slowest/median p10 (5 s) "
        f"{_fmt(summary_5s.min_over_median_p10 if summary_5s else None, '.3f')}; "
        f"slow clients persistent {counts.get('persistent', 0)}, "
        f"transient {counts.get('transient', 0)} of {sum(counts.values())}; "
        f"{_latency_text(steady)}"
    )


LiveRowKey = Tuple[Any, ...]


@dataclass(frozen=True)
class LiveFairness:
    """What the fairness table and lines show of one SteadyAnalysis.

    Kept instead of the analysis, whose per-client series would otherwise stay
    in memory for every live CSV until the tables print.
    """

    window: SteadyWindow
    interval_ms: int
    latency: Optional[LatencySummary]
    window_ms: Dict[str, int]
    summaries: Dict[str, Optional[WindowSummary]]
    counts: Dict[str, int]

    @classmethod
    def of(cls, steady: SteadyAnalysis) -> "LiveFairness":
        """Summarize one domain's steady analysis."""
        return cls(
            steady.window,
            steady.interval_ms,
            steady.latency,
            {label: series.window_ms for label, series in steady.series.items()},
            {label: steady.summary(label) for label in steady.series},
            steady.class_counts(),
        )

    def summary(self, label: str) -> Optional[WindowSummary]:
        """Steady statistics of one window size, or None without windows."""
        return self.summaries.get(label)

    def class_counts(self) -> Dict[str, int]:
        """Client count per class."""
        return self.counts


def live_row_key(item: Any, phase: str) -> LiveRowKey:
    """Key matching a table row (metric) to a live domain of the same run."""
    return (*_live_metrics_key(item), phase.upper())


def _seconds_label(milliseconds: Set[int], nominal: str) -> str:
    """'4.8s' when every row shares one length, else the nominal label."""
    if len(milliseconds) == 1:
        return f"{next(iter(milliseconds)) / 1000:g}s"
    return nominal


def _window_label(steadies: Sequence[LiveFairness], label: str, nominal: str):
    lengths = {s.window_ms[label] for s in steadies if label in s.window_ms}
    return _seconds_label(lengths, nominal)


def _latency_ms(value_us: Optional[float]) -> str:
    return NO_VALUE if value_us is None else format_with_sig_figs(value_us / 1000)


def _live_table_cells(steady: LiveFairness) -> List[str]:
    """Steady, Jain 5 s, Jain 30 s, slowest/median, slow clients, latency."""
    if not steady.window.available:
        return ["none"] + [NO_VALUE] * 10
    window, summary_5s = steady.window, steady.summary(WINDOW_5S)
    counts, latency = steady.class_counts(), steady.latency
    total = sum(counts.values())
    jains = [_jain_text(label, steady, "").strip() for label in (WINDOW_5S, WINDOW_30S)]
    return [
        f"{window.start_ms / 1000:.1f}",
        f"{window.end_ms / 1000:.1f}",
        *jains,
        _fmt(summary_5s.min_over_median_p10 if summary_5s else None, ".3f"),
        (
            f"{counts[CLASS_PERSISTENT]}+{counts[CLASS_TRANSIENT]} of {total}"
            if total
            else NO_VALUE
        ),
        _latency_ms(latency.p50_us if latency else None),
        _latency_ms(latency.p90_us if latency else None),
        _latency_ms(latency.max_us if latency and latency.max_per_io else None),
        _fmt(latency.max_over_p50 if latency else None, ".2f"),
        _fmt(latency.client_ratio_max if latency else None, ".2f"),
    ]


def _short_host(service: str) -> str:
    """A service's display name: no port, and no domain unless an address."""
    host = service.split(":", 1)[0]
    first = host.split(".", 1)[0]
    return host if first.isdigit() else first


def _straggler_text(metric: ElbenchoMetrics) -> str:
    """'host 2.4x': the client with the highest final p99 and its ratio to the
    phase's overall p99; '-' without per-service results."""
    found = services_lib.straggler_ratio(
        metric.services, metric.lat_pct_99 * 1e6 if metric.lat_pct_99 else None
    )
    if found is None:
        return NO_VALUE
    host, _, ratio = found
    return _short_host(host) + ("" if ratio is None else f" {ratio:.2f}x")


def _live_table_columns(
    metrics: Sequence[ElbenchoMetrics], steadies: Sequence[LiveFairness]
) -> List[List[str]]:
    """Display columns: row identity, then the aligned live cells."""
    cells = [_live_table_cells(steady) for steady in steadies]
    columns = [list(column) for column in zip(*cells)]
    starts, ends = columns[0], columns[1]
    start_width = max(len(value) for value in starts)
    end_width = max(len(value) for value in ends)
    steady_column = [
        (
            start
            if start == "none"
            else f"{start.rjust(start_width)}-{end.rjust(end_width)}"
        )
        for start, end in zip(starts, ends)
    ]
    for index in (6, 7, 8, 10):
        columns[index] = align_decimal_points(columns[index])
    columns.append([_straggler_text(metric) for metric in metrics])
    return [
        [str(metric.nodes) for metric in metrics],
        [str(metric.threads) for metric in metrics],
        [str(metric.io_depth) for metric in metrics],
        steady_column,
        *columns[2:],
    ]


def _render_header_groups(
    groups: Sequence[Tuple[str, int]], widths: Sequence[int]
) -> str:
    """One header line; a label spanning several columns is centered in dashes."""
    parts, column = [], 0
    for label, span in groups:
        width = sum(widths[column : column + span]) + 3 * (span - 1)
        if span > 1:
            parts.append(f" {label} ".center(width, "-"))
        else:
            parts.append(label.ljust(width) if column < 3 else label.rjust(width))
        column += span
    return " | ".join(parts)


def _spread_cells(services: Optional[dict], key: str, scale: float):
    """(slowest, fastest, fastest/slowest) text cells of a rate spread."""
    spread = services_lib.rate_spread(services, key)
    if spread is None:
        return [NO_VALUE] * 3
    ratio = services_lib.spread_ratio(spread)

    def cell(rate: Optional[float], host: Optional[str]) -> str:
        if rate is None:
            return NO_VALUE
        text = format_with_sig_figs(rate / scale)
        return f"{text} ({_short_host(host)})" if host else text

    return [
        cell(spread.get("min"), spread.get("min_host")),
        cell(spread.get("max"), spread.get("max_host")),
        NO_VALUE if ratio is None else f"{ratio:.2f}",
    ]


SERVICE_SPREAD_HEADING = "Per-service spread"


def print_service_spread_table(metrics: Sequence[ElbenchoMetrics]) -> None:
    """Print the slowest and fastest service rates of each row (from final
    --svcstats minmax results; needs no live CSV), when any row has them."""
    rows = [metric for metric in metrics if metric.services]
    if not any(
        services_lib.rate_spread(metric.services, key) is not None
        for metric in rows
        for key in ("ops_per_s", "bytes_per_s")
    ):
        return
    headers = [
        "Nodes",
        "Thrds",
        "IODep",
        "Slowest ops/s",
        "Fastest ops/s",
        "fast/slow",
        "Slowest MiB/s",
        "Fastest MiB/s",
        "fast/slow",
    ]
    table = []
    for metric in metrics:
        table.append(
            [str(metric.nodes), str(metric.threads), str(metric.io_depth)]
            + _spread_cells(metric.services, "ops_per_s", 1.0)
            + _spread_cells(metric.services, "bytes_per_s", MIB_BYTES)
        )
    widths = [max(len(h), *(len(r[i]) for r in table)) for i, h in enumerate(headers)]
    print(f"\n{SERVICE_SPREAD_HEADING} (slowest and fastest service, from --svcstats)")
    print(
        " | ".join(
            h.ljust(w) if i < 3 else h.rjust(w)
            for i, (h, w) in enumerate(zip(headers, widths))
        )
    )
    print("-" * (sum(widths) + 3 * (len(widths) - 1)))
    for row in table:
        print(
            " | ".join(
                v.ljust(w) if i < 3 else v.rjust(w)
                for i, (v, w) in enumerate(zip(row, widths))
            )
        )


def print_elbencho_version_line(metrics: Sequence[ElbenchoMetrics]) -> None:
    """Echo the elbencho version(s) that produced a table's rows."""
    versions = sorted({m.elbencho_version for m in metrics if m.elbencho_version})
    if versions:
        print(f"Elbencho version: {', '.join(versions)}")


# Display-column indexes of the elbencho 3.4 live table columns, which are
# omitted when every row is empty.
_LIVE_MAX_MS = 10
_NEW_LIVE_COLUMNS = (_LIVE_MAX_MS, 12, 13)


def _live_table_spec(window_5s: str, window_30s: str) -> List[Tuple[str, str]]:
    """(top group label, column label) of every live table column."""
    return [
        ("", "Nodes"),
        ("", "Thrds"),
        ("", "IODep"),
        ("Steady", "window (s)"),
        ("Jain p50/min", window_5s),
        ("Jain p50/min", window_30s),
        ("Slowest/med", f"p10, {window_5s}"),
        ("Slow clients", "pers+trans"),
        ("Interval mean latency", "p50 (ms)"),
        ("Interval mean latency", "p90 (ms)"),
        ("Max latency", "ms"),
        ("Max latency", "max/p50"),
        ("Client lat", "worst/med"),
        ("Highest p99 client", "name, x fleet p99"),
    ]


def _group_spans(names: Sequence[str]) -> List[Tuple[str, int]]:
    """Top labels with the span of each run of equal non-empty names."""
    groups: List[Tuple[str, int]] = []
    for name in names:
        if name and groups and groups[-1][0] == name:
            groups[-1] = (name, groups[-1][1] + 1)
        else:
            groups.append((name, 1))
    return groups


def _live_caption(interval: str, keep: Sequence[int]) -> str:
    """The table caption, describing only the columns shown."""
    if not any(index in keep for index in _NEW_LIVE_COLUMNS):
        return (
            f"latency is the mean of each {interval} interval, not a per-I/O percentile"
        )
    caption = (
        f"p50 and p90 are means of each {interval} interval, not per-I/O percentiles"
    )
    if _LIVE_MAX_MS in keep:
        caption += (
            "; max is the largest single I/O, or for older elbencho the "
            "largest interval mean"
        )
    if _NEW_LIVE_COLUMNS[2] in keep:
        caption += "; the p99 client is from the final results"
    return caption


def print_live_fairness_table(
    metrics: Sequence[ElbenchoMetrics],
    live: Dict[LiveRowKey, LiveFairness],
) -> None:
    """Print the live steady-state table for the rows of one terminal table."""
    rows = [
        (metric, live[key])
        for metric in metrics
        if (key := live_row_key(metric, metric.operation)) in live
    ]
    if not rows:
        return
    row_metrics = [metric for metric, _ in rows]
    steadies = [steady for _, steady in rows]
    window_5s = _window_label(steadies, WINDOW_5S, "5s")
    interval = _seconds_label({steady.interval_ms for steady in steadies}, "live")
    columns = _live_table_columns(row_metrics, steadies)
    spec = _live_table_spec(window_5s, _window_label(steadies, WINDOW_30S, "30s"))
    # elbencho 3.4 columns are shown only when some row has a value.
    keep = [
        index
        for index in range(len(columns))
        if index not in _NEW_LIVE_COLUMNS
        or any(value.strip() != NO_VALUE for value in columns[index])
    ]
    columns = [columns[index] for index in keep]
    spec = [spec[index] for index in keep]
    if _LIVE_MAX_MS not in keep:
        spec = [
            (
                ("Interval mean latency", label)
                if group == "Max latency"
                else (group, label)
            )
            for group, label in spec
        ]
    groups = _group_spans([group for group, _ in spec])
    labels = [label for _, label in spec]
    widths = [
        max(len(label), *(len(value) for value in column))
        for label, column in zip(labels, columns)
    ]
    widths[0:3] = [max(width, 5) for width in widths[0:3]]
    # A top label wider than its columns widens the last of them; a spanning
    # label also needs room for one dash on each side.
    span_start = 0
    for label, span in groups:
        span_end = span_start + span
        needed = len(label) + (2 if span > 1 else 0)
        widths[span_end - 1] += max(
            0, needed - sum(widths[span_start:span_end]) - 3 * (span - 1)
        )
        span_start = span_end
    print(
        f"\n{LIVE_FAIRNESS_HEADING} (steady window only; "
        + _live_caption(interval, keep)
        + ")"
    )
    print(_render_header_groups(groups, widths))
    print(_render_header_groups([(label, 1) for label in labels], widths))
    print("-" * (sum(widths) + 3 * (len(widths) - 1)))
    for values in zip(*columns):
        print(_render_header_groups([(value, 1) for value in values], widths))
    for metric, steady in rows:
        if not steady.window.available:
            reason = STEADY_REASON_TEXT.get(steady.window.reason, steady.window.reason)
            print(
                f"No steady window for Nodes {metric.nodes}, Thrds "
                f"{metric.threads}, IODep {metric.io_depth}: {reason}"
            )


def _report_live_domain(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    analysis: LiveAnalysis,
    metadata: LiveFileMetadata,
    domain_key: LiveDomainKey,
    domain: DomainAnalysis,
    steady: SteadyAnalysis,
    output_dir: str,
    options: LiveReportOptions,
    services: Optional[dict] = None,
) -> None:
    """Generate aggregate, fairness and optional client reports for one domain."""
    aggregate_path = plot_aggregate_timeseries(metadata, domain, steady, output_dir)
    if aggregate_path:
        eprint(f"Generated live aggregate plot: {aggregate_path}")
    elif not domain.aggregate_points:
        eprint(f"No Rank=Total rows for {metadata.stem} {domain_key.label}")
    fairness_path = plot_fairness_timeseries(metadata, domain, steady, output_dir)
    if fairness_path:
        eprint(f"Generated live fairness plot: {fairness_path}")
    if domain.diagnostics:
        diagnostics = ", ".join(
            f"{name}={count}" for name, count in sorted(domain.diagnostics.items())
        )
        eprint(f"Live CSV diagnostics for {domain_key.label}: {diagnostics}")
    _report_live_client_domain(
        analysis, metadata, domain_key, domain, steady, output_dir, options, services
    )


def _detail_subset(
    detail: WindowedClientDetail, clients: Sequence[LiveClientId]
) -> WindowedClientDetail:
    """The windowed detail of ``clients`` only, in their order."""
    return WindowedClientDetail(
        list(clients),
        {client: detail.rates_mib_s[client] for client in clients},
        {client: detail.ratios[client] for client in clients},
    )


def _report_live_client_domain(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    analysis: LiveAnalysis,
    metadata: LiveFileMetadata,
    domain_key: LiveDomainKey,
    domain: DomainAnalysis,
    steady: SteadyAnalysis,
    output_dir: str,
    options: LiveReportOptions,
    services: Optional[dict] = None,
) -> None:
    """Generate bounded-detail client reports for one extended live domain."""
    if not domain.has_extended_rows:
        eprint(
            f"No extended client rows for {metadata.stem} "
            f"{domain_key.label}; skipping per-client reports"
        )
        return
    summary_paths = write_client_summaries(
        metadata, domain, steady, output_dir, services
    )
    eprint(f"Generated live client summaries: {', '.join(summary_paths)}")
    timeseries_clients = classified_clients(steady, options.max_timeseries_lines)
    heatmap_clients = select_heatmap_rows(steady, options.max_heatmap_rows)
    if not timeseries_clients:
        eprint(
            f"No slow clients in the steady window for "
            f"{metadata.stem} {domain_key.label}; "
            "plotting representative clients"
        )
        timeseries_clients = heatmap_clients[: options.max_timeseries_lines]
    detail_clients = list(dict.fromkeys([*timeseries_clients, *heatmap_clients]))
    detail = collect_windowed_client_detail(analysis, domain, steady, detail_clients)
    report_paths = (
        plot_client_timeseries(
            metadata,
            domain,
            steady,
            _detail_subset(detail, timeseries_clients),
            output_dir,
        ),
        plot_client_ratio_heatmap(
            metadata,
            domain,
            steady,
            _detail_subset(detail, heatmap_clients),
            output_dir,
        ),
    )
    for report_path in report_paths:
        if report_path:
            eprint(f"Generated live per-client plot: {report_path}")


def emit_live_fairness(lines: List[str], output_dir: str) -> None:
    """Print the Live fairness block and append it to report.txt."""
    if not lines:
        return
    block = "\n".join(["", LIVE_FAIRNESS_HEADING, *lines, ""])
    print(block)
    report_path = os.path.join(output_dir, REPORT_TXT_FILENAME)
    with open(report_path, "a", encoding="utf-8") as handle:
        handle.write(block + "\n")


def _elbencho_find_last_operation_section(
    content: str,
    operation: str,
) -> Optional[str]:
    """Return the last READ/WRITE Elapsed time block in a (possibly resumed) .out."""
    op_pattern = rf"{operation}\s+Elapsed time.*?(?:---|\Z)"
    matches = list(re.finditer(op_pattern, content, re.DOTALL))
    if not matches:
        return None
    return matches[-1].group(0)


def _elbencho_apply_out_section_histogram_and_percentiles(
    metric: ElbenchoMetrics,
    op_text: str,
) -> None:
    """Fill histogram and IO latency percentiles from one .out operation section."""
    lat_pct_match = re.search(r"IO lat % us\s+:\s+\[ ([^\]]+) \]", op_text)
    if lat_pct_match:
        percentiles_str = lat_pct_match.group(1)

        found: Set[str] = set()

        def extract_percentile(name: str, default: float = 0) -> float:
            match = re.search(rf"(?<![0-9]){name}%<=(\d+)", percentiles_str)
            if match:
                found.add(name)
                return float(match.group(1)) / 1_000_000
            return default

        metric.lat_pct_1 = extract_percentile("1")
        metric.lat_pct_50 = extract_percentile("50")
        metric.lat_pct_75 = extract_percentile("75")
        metric.lat_pct_99 = extract_percentile("99")
        metric.lat_pct_found = frozenset(found)

    hist_match = re.search(r"IO lat hist\s+:\s+\[ ([^\]]+) \]", op_text)
    if hist_match:
        hist_str = hist_match.group(1)
        metric.histogram = {}
        for item in hist_str.split(","):
            item = item.strip()
            if ":" not in item:
                continue
            bucket, count = item.split(":", 1)
            bucket = bucket.strip()
            count = count.strip()
            if count.isdigit():
                bucket_sec = float(bucket) / 1_000_000
                metric.histogram[bucket_sec] = metric.histogram.get(
                    bucket_sec, 0
                ) + int(count)


def _elbencho_dedupe_latest_operation_metrics(
    metrics: List[ElbenchoMetrics],
) -> List[ElbenchoMetrics]:
    """Keep one coherent latest attempt when resume retries append CSV rows."""
    latest_attempt: List[ElbenchoMetrics] = []
    last_rank = -1
    operation_rank = {"WRITE": 0, "READ": 1}
    for metric in metrics:
        op = metric.operation.upper()
        if op not in operation_rank:
            continue
        rank = operation_rank[op]
        # A repeated operation or a move back from READ to WRITE starts a new
        # attempt. Do not combine its partial phases with an older attempt.
        if latest_attempt and rank <= last_rank:
            latest_attempt = []
        latest_attempt.append(metric)
        last_rank = rank
    return latest_attempt


def add_elbencho_out_file_metrics(
    out_file: str,
    metrics: List[ElbenchoMetrics],
    latency_from_out: bool = True,
) -> None:
    """Parse an elbencho .out file, extract histogram and percentile data,
       and add them to the given metrics.

    Args:
        out_file: Path to the .out file
        metrics: List of ElbenchoMetrics objects to which we add data
        latency_from_out: False when a --jsonfile supplied the latency
            percentiles and histogram; only the sweep log lines are read.
    """

    # Read the file
    with open(out_file, "r", encoding="utf-8") as f:
        content = f.read()

    wr_dur = _WR_IO_DURATION_LOG_RE.search(content)
    if wr_dur:
        sweep_secs = int(wr_dur.group(1))
        for metric in metrics:
            if metric.io_duration_sec == 0:
                metric.io_duration_sec = sweep_secs

    apply_sweep_auxiliary_log_lines(content, metrics)
    if not latency_from_out:
        return

    # Parse the output file for each operation (last section wins on resume append)
    for metric in metrics:
        operation = metric.operation
        op_text = _elbencho_find_last_operation_section(content, operation)
        if not op_text:
            continue
        _elbencho_apply_out_section_histogram_and_percentiles(metric, op_text)


def _elbencho_csv_first_line_is_headerless(first_line: str) -> bool:
    """True when the first line is data (ISO timestamp) and not a column header row."""
    if not first_line.strip():
        return False
    try:
        row = next(csv.reader([first_line]))
    except csv.Error:
        return False
    if not row:
        return False
    first = row[0].strip()
    if first == _ELBE_CSV_LABEL_FIRST_CELL:
        return False
    return bool(_ELBE_CSV_TS_FIRST_LINE_RE.match(first))


def _find_elbencho_csv_op_index(row: List[str]) -> Optional[int]:
    for idx, cell in enumerate(row):
        if cell in _ELBE_CSV_KNOWN_PHASE_OPS:
            return idx
    return None


def _elbencho_headerless_row_to_dict(row: List[str]) -> Optional[Dict[str, str]]:
    """Build a DictReader-shaped row from a headerless Statistics CSV line."""
    op_idx = _find_elbencho_csv_op_index(row)
    if op_idx is None or op_idx < _ELBE_CSV_FILE_SIZE_COLS_BEFORE_OP:
        return None
    min_len = op_idx + _ELBE_CSV_OFF_OP_TO_IO_LAT_MIN + 3
    if len(row) < min_len:
        return None
    fs_idx = op_idx - _ELBE_CSV_FILE_SIZE_COLS_BEFORE_OP
    cmd = row[-1]
    iops_idx = op_idx + _ELBE_CSV_OFF_OP_TO_IOPS_FIRST
    mibs_idx = op_idx + _ELBE_CSV_OFF_OP_TO_MIBS_FIRST
    lat0 = op_idx + _ELBE_CSV_OFF_OP_TO_IO_LAT_MIN
    out: Dict[str, str] = {
        "operation": row[op_idx],
        CSV_COL_TIME_MS_FIRST: row[op_idx + 1],
        CSV_COL_TIME_MS_LAST: row[op_idx + 2],
        "IOPS [first]": row[iops_idx],
        "MiB/s [first]": row[mibs_idx],
        CSV_COL_IO_LAT_US_MIN: row[lat0],
        CSV_COL_IO_LAT_US_AVG: row[lat0 + 1],
        CSV_COL_IO_LAT_US_MAX: row[lat0 + 2],
        "direct IO": "1" if "--direct" in cmd else "0",
        "random": "1" if "--rand" in cmd else "0",
        "command": cmd,
        "file size": row[fs_idx],
    }
    # IOPS/MiB [last] sit at +1 past [first] in the phase block (see comment on offsets).
    if len(row) >= op_idx + 9:
        out[CSV_COL_IOPS_LAST] = row[op_idx + 6]
        out[CSV_COL_MIB_S_LAST] = row[op_idx + 8]
    return out


def _elbencho_csv_parse_direct_io(row: Dict[str, str]) -> int:
    try:
        return 1 if row["direct IO"] == "1" else 0
    except KeyError:
        eprint("Error: CSV is missing required 'direct IO' column")
        sys.exit(1)


def _elbencho_csv_parse_random_io(row: Dict[str, str]) -> int:
    try:
        return 1 if row["random"] == "1" else 0
    except KeyError:
        eprint(
            "Warning: 'random' column not found in CSV row "
            f"{row.get('operation', '')}. Defaulting to sequential (0)."
        )
        return 0


def _elbencho_csv_parse_command(row: Dict[str, str]) -> str:
    try:
        command = strip_hosts_from_command(row["command"])
    except KeyError:
        eprint(
            "Warning: 'command' column not found in CSV. "
            f"Available columns: {list(row.keys())}"
        )
        return ""
    if not command and "command" in row:
        eprint(
            "Warning: Command field is present but empty in row: "
            f"{row.get('operation', '')}"
        )
    return command


def _elbencho_csv_parse_float_field(row: Dict[str, str], key: str) -> float:
    try:
        return float(row.get(key, 0) or 0)
    except (ValueError, TypeError):
        return 0.0


def _elbencho_csv_parse_optional_float(
    row: Dict[str, str], key: str
) -> Optional[float]:
    """Return a CSV cell as float, or None when absent, empty, malformed or
    non-finite."""
    raw = row.get(key, "")
    if raw is None or not str(raw).strip():
        return None
    try:
        value = float(raw)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def _elbencho_csv_parse_optional_ms(row: Dict[str, str], key: str) -> Optional[int]:
    """Return a CSV millisecond cell, keeping a measured 0; None if unusable."""
    value = _elbencho_csv_parse_optional_float(row, key)
    return int(value) if value is not None and value >= 0 else None


def _elbencho_csv_parse_io_lat_us_to_sec(row: Dict[str, str], key: str) -> float:
    if key not in row or not row[key]:
        return 0.0
    try:
        return float(row[key]) / 1_000_000
    except (ValueError, TypeError) as exc:
        eprint(f"Warning: Error parsing latency values: {exc}")
        return 0.0


def _elbencho_csv_parse_file_size_bytes(row: Dict[str, str]) -> int:
    try:
        return int(row["file size"])
    except (ValueError, TypeError, KeyError) as exc:
        eprint(f"Warning: Error parsing file size: {exc}")
        return 0


def _elbencho_csv_row_has_numeric_metrics(
    iops: float,
    throughput_mib_s: float,
    min_lat_sec: float,
    avg_lat_sec: float,
    max_lat_sec: float,
) -> bool:
    return bool(
        iops > 0
        or throughput_mib_s > 0
        or min_lat_sec > 0
        or avg_lat_sec > 0
        or max_lat_sec > 0
    )


def _try_append_elbencho_metric_from_csv_row(
    row: Dict[str, str],
    filename_params: Dict[str, Any],
    metrics: List[ElbenchoMetrics],
) -> None:
    """Parse one CSV row dict and append an ElbenchoMetrics if the row has benchmark data."""
    operation = row.get("operation", "").upper()
    if operation not in ("READ", "WRITE"):
        return

    direct_io = _elbencho_csv_parse_direct_io(row)
    random_io = _elbencho_csv_parse_random_io(row)
    command = _elbencho_csv_parse_command(row)
    io_duration_sec = parse_timelimit_seconds_from_command(command)
    phase_wall_duration_ms = _phase_wall_duration_ms_from_csv_row(row)
    phase_first_duration_ms = _phase_first_duration_ms_from_csv_row(row)

    iops = _elbencho_csv_parse_float_field(row, "IOPS [first]")
    throughput_mib_s = _elbencho_csv_parse_float_field(row, "MiB/s [first]")
    throughput_mb_s = normalize_throughput_to_mb(throughput_mib_s)
    throughput_gbps = mib_to_gbps(throughput_mib_s)

    min_lat_sec = _elbencho_csv_parse_io_lat_us_to_sec(row, CSV_COL_IO_LAT_US_MIN)
    avg_lat_sec = _elbencho_csv_parse_io_lat_us_to_sec(row, CSV_COL_IO_LAT_US_AVG)
    max_lat_sec = _elbencho_csv_parse_io_lat_us_to_sec(row, CSV_COL_IO_LAT_US_MAX)

    file_size_bytes = _elbencho_csv_parse_file_size_bytes(row)

    if not _elbencho_csv_row_has_numeric_metrics(
        iops,
        throughput_mib_s,
        min_lat_sec,
        avg_lat_sec,
        max_lat_sec,
    ):
        return

    io_size = filename_params["io_size"]
    nodes = filename_params["nodes"]
    threads = filename_params["threads"]
    io_depth = filename_params["io_depth"]
    datestamp = filename_params["datestamp"]

    metric = ElbenchoMetrics(
        io_size=io_size,
        nodes=nodes,
        threads=threads,
        io_depth=io_depth,
        operation=operation,
        datestamp=datestamp,
        is_multi_node=False,
        iops=iops,
        throughput_mib_s=throughput_mib_s,
        throughput_mb_s=throughput_mb_s,
        throughput_gbps=throughput_gbps,
        min_lat_sec=min_lat_sec,
        avg_lat_sec=avg_lat_sec,
        max_lat_sec=max_lat_sec,
        lat_pct_1=0,
        lat_pct_50=0,
        lat_pct_75=0,
        lat_pct_99=0,
        direct_io=direct_io,
        random_io=random_io,
        command=command,
        file_size_bytes=file_size_bytes,
        io_duration_sec=io_duration_sec,
        phase_wall_duration_ms=phase_wall_duration_ms,
        phase_first_duration_ms=phase_first_duration_ms,
        time_ms_first=_elbencho_csv_parse_optional_ms(row, CSV_COL_TIME_MS_FIRST),
        time_ms_last=_elbencho_csv_parse_optional_ms(row, CSV_COL_TIME_MS_LAST),
        iops_first=_elbencho_csv_parse_optional_float(row, "IOPS [first]"),
        throughput_mib_s_first=_elbencho_csv_parse_optional_float(row, "MiB/s [first]"),
        iops_last=_elbencho_csv_parse_optional_float(row, CSV_COL_IOPS_LAST),
        throughput_mib_s_last=_elbencho_csv_parse_optional_float(
            row, CSV_COL_MIB_S_LAST
        ),
        raw_command=row.get("command", "") or "",
        write_only_data_dir="",
        sweep_read_from_path="",
        treescan_size_stats_line="",
        treescan_file_count=0,
        treescan_avg_bytes=0,
        treescan_min_bytes=0,
        treescan_max_bytes=0,
        treescan_first_file_bytes=0,
        histogram={},
    )
    metrics.append(metric)


def parse_elbencho_csv_file(
    csv_file: str, filename_params: Dict[str, Any]
) -> List[ElbenchoMetrics]:
    """Parse an elbencho .csv file and extract all metrics except histogram
    and percentile data.

    Args:
        csv_file: Path to the .csv file
        filename_params: Parameters extracted from the filename

    Returns:
        List of ElbenchoMetrics objects with data from the CSV file
    """
    metrics: List[ElbenchoMetrics] = []

    try:
        with open(csv_file, "r", encoding="utf-8") as f:
            first_line = f.readline()
            if not first_line.strip():
                return []
            headerless = _elbencho_csv_first_line_is_headerless(first_line)
            f.seek(0)
            if headerless:
                reader = csv.reader(f, quoting=csv.QUOTE_MINIMAL)
                for row in reader:
                    as_dict = _elbencho_headerless_row_to_dict(row)
                    if as_dict is None:
                        continue
                    _try_append_elbencho_metric_from_csv_row(
                        as_dict, filename_params, metrics
                    )
            else:
                reader = csv.DictReader(f, quoting=csv.QUOTE_MINIMAL)
                for row in reader:
                    _try_append_elbencho_metric_from_csv_row(
                        row, filename_params, metrics
                    )

    except Exception as e:  # pylint: disable=broad-exception-caught
        eprint(f"Error parsing CSV file {csv_file}: {e}")
        traceback.print_exc()

    return _latest_attempt_with_file_sizes(metrics, "CSV")


def _latest_attempt_with_file_sizes(
    metrics: List[ElbenchoMetrics], source: str
) -> List[ElbenchoMetrics]:
    """Give a READ without a file size the WRITE's; keep the latest attempt."""
    non_zero_sizes = {m.file_size_bytes for m in metrics if m.file_size_bytes > 0}
    if len(non_zero_sizes) > 1:
        raise ValueError(f"Multiple non-zero file sizes found in {source} file")
    write_file_size = non_zero_sizes.pop() if non_zero_sizes else 0

    for metric in metrics:
        if metric.operation == "READ" and metric.file_size_bytes == 0:
            metric.file_size_bytes = write_file_size

    return _elbencho_dedupe_latest_operation_metrics(metrics)


def _us_to_sec(value_us: Optional[float]) -> float:
    return (value_us or 0.0) / 1_000_000


def _mib_s(bytes_per_s: Optional[float]) -> Optional[float]:
    return None if bytes_per_s is None else bytes_per_s / 1048576


def _apply_json_latency_detail(metric: ElbenchoMetrics, latency: LatencyStats) -> None:
    """Percentiles and histogram, as the .out "IO lat % us"/"IO lat hist" give."""
    found = set()
    for name, _ in PERCENTILE_FIELDS:
        value = latency.percentiles_us.get(name)
        if value is not None:
            setattr(metric, f"lat_pct_{name}", value / 1_000_000)
            found.add(name)
    metric.lat_pct_found = frozenset(found)
    metric.histogram = {
        bucket_us / 1_000_000: count
        for bucket_us, count in latency.histogram_us.items()
    }


def _json_phase_metric(
    phase: PhaseResult, filename_params: Dict[str, Any]
) -> Optional[ElbenchoMetrics]:
    """One READ/WRITE --jsonfile phase as metrics; the CSV row reader's twin."""
    operation = phase.phase_type.upper()
    if operation not in ("READ", "WRITE"):
        return None
    first, last = phase.first, phase.last
    latency = phase.io_latency or LatencyStats()
    throughput_mib_s = _mib_s(first.bytes_per_s) or 0.0
    lat_sec = [_us_to_sec(v) for v in (latency.min_us, latency.avg_us, latency.max_us)]
    if not _elbencho_csv_row_has_numeric_metrics(
        first.iops or 0.0, throughput_mib_s, *lat_sec
    ):
        return None
    command = strip_hosts_from_command(phase.command)
    metric = ElbenchoMetrics(
        io_size=filename_params["io_size"],
        nodes=filename_params["nodes"],
        threads=filename_params["threads"],
        io_depth=filename_params["io_depth"],
        operation=operation,
        datestamp=filename_params["datestamp"],
        is_multi_node=False,
        iops=first.iops or 0.0,
        throughput_mib_s=throughput_mib_s,
        throughput_mb_s=normalize_throughput_to_mb(throughput_mib_s),
        throughput_gbps=mib_to_gbps(throughput_mib_s),
        min_lat_sec=lat_sec[0],
        avg_lat_sec=lat_sec[1],
        max_lat_sec=lat_sec[2],
        lat_pct_1=0,
        lat_pct_50=0,
        lat_pct_75=0,
        lat_pct_99=0,
        direct_io=int(bool(phase.direct_io)),
        random_io=int(bool(phase.random_offsets)),
        command=command,
        file_size_bytes=phase.file_size or 0,
        io_duration_sec=parse_timelimit_seconds_from_command(command),
        phase_wall_duration_ms=last.elapsed_ms or 0,
        phase_first_duration_ms=first.elapsed_ms or 0,
        time_ms_first=first.elapsed_ms,
        time_ms_last=last.elapsed_ms,
        iops_first=first.iops,
        throughput_mib_s_first=_mib_s(first.bytes_per_s),
        iops_last=last.iops,
        throughput_mib_s_last=_mib_s(last.bytes_per_s),
        raw_command=phase.command,
        elbencho_version=phase.version or None,
        services=services_object(phase.services),
    )
    _apply_json_latency_detail(metric, latency)
    return metric


def parse_elbencho_json_file(
    json_file: str, filename_params: Dict[str, Any]
) -> List[ElbenchoMetrics]:
    """Parse an elbencho --jsonfile (3.4+): rates, latency, percentiles,
    histogram and per-service results in one pass.

    Raises OSError or ValueError when the file cannot be read or decoded.
    """
    metrics = [
        metric
        for phase in read_phase_results(json_file)
        if (metric := _json_phase_metric(phase, filename_params)) is not None
    ]
    return _latest_attempt_with_file_sizes(metrics, "JSON")


def parse_elbencho_files(base_filename: str) -> List[ElbenchoMetrics]:
    """Parse one run's elbencho output files and extract metrics.

    A .json (elbencho 3.4+ --jsonfile) supplies every result; the .out then
    adds only the sweep log lines. Without a .json (older results), the .csv
    supplies the rates and the .out the percentiles and histogram.

    Args:
        base_filename: Base path of the elbencho output files (without
        extension)

    Returns:
        List of ElbenchoMetrics objects
    """
    out_file = f"{base_filename}.out"
    use_json = os.path.exists(f"{base_filename}.json")
    data_file = f"{base_filename}.json" if use_json else f"{base_filename}.csv"

    if not os.path.exists(out_file) or not os.path.exists(data_file):
        raise FileNotFoundError(
            f"One or both required files missing: {out_file} or {data_file}"
        )

    # Get the directory and base name for extracting info from filename
    basename = os.path.basename(base_filename)

    # Extract parameters from the benchmark filename
    filename_params = parse_benchmark_filename(basename)
    if not filename_params:
        raise ValueError(
            "Cannot parse benchmark parameters from " f"filename: {basename}"
        )

    metrics = []
    parse_data_file = parse_elbencho_json_file if use_json else parse_elbencho_csv_file
    try:
        metrics = parse_data_file(data_file, filename_params)
        eprint(f"Extracted base metrics from {data_file}")
    except Exception as e:  # pylint: disable=broad-exception-caught
        eprint(f"Error parsing {data_file}: {e}")
        traceback.print_exc()

    # If we found no metrics, we can't proceed
    if not metrics:
        eprint(
            f"Warning: No valid metrics found in {data_file}. Check if file exists and has correct format."
        )
        return []

    # Add the sweep log lines and, without a .json, histogram and percentiles
    try:
        add_elbencho_out_file_metrics(out_file, metrics, latency_from_out=not use_json)
        eprint(f"Extracted sweep annotations and latency data from {out_file}")
    except Exception as e:  # pylint: disable=broad-exception-caught
        eprint(f"Error parsing {out_file}: {e}")
        traceback.print_exc()

    result_dir = os.path.dirname(base_filename) or "."
    apply_treescan_from_directory_scan(result_dir, metrics, base_filename)
    for metric in metrics:
        metric.result_dir = os.path.normpath(result_dir)

    return metrics


# --- Machine-readable results (fragment / document) --------------------------

PHASE_DELETE = "delete"
STATE_COMPLETE = "complete"
STATE_PARTIAL = "partial"
STATE_MISSING = "missing"
STATE_UNPARSEABLE = "unparseable"
STATE_NOT_REPORTED = "not_reported"
WORKLOAD_NULL = "null"
WORKLOAD_NOT_APPLICABLE = "not_applicable"
WORKLOAD_INCOMPLETE = "incomplete"
ENV_LIVEINT = "ELBENCHO_LIVEINT"
LIVE_NOT_CAPTURED = "not_captured"
LIVE_NOT_REQUESTED = "not_requested"
LIVE_UNREADABLE = "unreadable"
LIVE_SUFFIX = ".live.csv"
LIVE_LEVEL_NONE = "none"
LIVE_LEVEL_FULL = "full"
RESULT_EXTENSIONS = (".csv", ".json", ".out", ".out" + VERSION_SUFFIX, LIVE_SUFFIX)
RESULTS_LIVE_DIRNAME = "results.live"
RESULTS_DEFAULT_FILENAME = "results.json"
EXIT_INCOMPLETE = 3
PHASE_ORDER = (PHASE_WRITE, PHASE_READ, PHASE_DELETE)
PERCENTILE_FIELDS = (("1", "p1"), ("50", "p50"), ("75", "p75"), ("99", "p99"))


@dataclass(frozen=True)
class ReportFilters:
    """The --only-* sets that restrict which executions a report covers."""

    sizes: Optional[Set[str]] = None
    threads: Optional[Set[int]] = None
    nodes: Optional[Set[int]] = None
    iodepths: Optional[Set[int]] = None

    def allows(self, nodes: int, io_size: str, threads: int, io_depth: int) -> bool:
        """True when every non-empty filter contains the coordinate."""
        return all(
            (
                not self.sizes or io_size in self.sizes,
                not self.threads or threads in self.threads,
                not self.nodes or nodes in self.nodes,
                not self.iodepths or io_depth in self.iodepths,
            )
        )


@dataclass(frozen=True)
class LiveRequest:
    """Live CSV analysis settings for the results export."""

    level: str
    shortfall_percent: float
    min_slow_windows: int
    selection_limits: Tuple[int, int]
    sidecar_dir: Optional[str]
    configured_interval_ms: Optional[int]
    # Keeps sidecar names unique when several inputs share one document.
    sidecar_group: str = ""


@dataclass(frozen=True)
class LedgerExecution:
    """One executions/NNNN.sh definition (execution_id None: no ledger entry)."""

    execution_id: Optional[str]
    coordinates: ExecutionCoordinates
    exports: Dict[str, str]


@dataclass
class IoResultsInput:
    """Everything the IO fragment builder needs from one input directory."""

    input_dir: str
    env: dict
    filters: ReportFilters
    live: LiveRequest
    # Base filenames (path without .csv/.out) of the result pairs.
    bases: List[str]


def load_io_ledger(input_dir: str) -> List[LedgerExecution]:
    """Read every executions/NNNN.sh of one result directory, in ID order."""
    ledger: List[LedgerExecution] = []
    for path in sorted((Path(input_dir) / "executions").glob("[0-9]*.sh")):
        if not path.stem.isdigit():
            continue
        definition = _read_io_definition(path)
        if definition is not None:
            ledger.append(
                LedgerExecution(
                    path.stem,
                    _execution_coordinates(definition),
                    dict(definition.exports),
                )
            )
    return ledger


def io_coordinates(ledger: LedgerExecution) -> Tuple[dict, str]:
    """Build the coordinates object and coordinate_key of one IO execution."""
    coords = ledger.coordinates
    return fs_coordinates.io_coordinates(
        IoDefinition(
            coords.nodes,
            coords.io_size,
            coords.threads,
            coords.io_depth,
            coords.configured_layout,
            ledger.exports,
        )
    )


def _workload_int(metadata: Optional[Dict[str, str]], key: str) -> Optional[int]:
    """Return a workload.tsv decimal, or None for null/pending/absent."""
    value = (metadata or {}).get(key, WORKLOAD_NULL)
    return int(value) if _CANONICAL_DECIMAL_RE.fullmatch(value) else None


def _workload_enum(metadata: Optional[Dict[str, str]], key: str) -> Optional[str]:
    if metadata is None:
        return None
    value = metadata.get(key, WORKLOAD_NULL)
    return None if value == WORKLOAD_NULL else value


def _scanned_file_sizes(metric: Optional[ElbenchoMetrics]) -> Optional[dict]:
    if metric is None or metric.treescan_file_count <= 0:
        return None
    return {
        "count": metric.treescan_file_count,
        "avg_bytes": metric.treescan_avg_bytes,
        "min_bytes": metric.treescan_min_bytes,
        "max_bytes": metric.treescan_max_bytes,
    }


def _dataset_workload_fields(metadata: Optional[Dict[str, str]]) -> dict:
    """Dataset fields only workload.tsv records; all null without it."""
    if metadata is None:
        return {
            "count_source": None,
            "files_per_node": None,
            "reader": None,
        }
    return {
        "count_source": _workload_enum(metadata, "dataset_count_source"),
        "files_per_node": {
            "requested": _workload_int(metadata, "requested_files_per_node"),
            "effective": _workload_int(metadata, "effective_files_per_node"),
        },
        "reader": {
            "nodes": _workload_int(metadata, "reader_nodes"),
            "threads_per_node": _workload_int(metadata, "reader_threads_per_node"),
            "io_depth": _workload_int(metadata, "reader_iodepth"),
        },
    }


def _dataset_object(
    ledger: LedgerExecution,
    env: dict,
    metadata: Optional[Dict[str, str]],
    metrics: List[ElbenchoMetrics],
) -> dict:
    """Build the dataset object from the ledger, workload.tsv and .out lines."""
    plan = phase_plan(ledger.exports)
    mapped = env.get("KUBECTL_MAPPED_READ_FROM")
    first = metrics[0] if metrics else None
    write_only_dir = next(
        (m.write_only_data_dir for m in metrics if m.write_only_data_dir), ""
    )
    layout = ledger.coordinates.configured_layout
    if metadata is not None:
        layout = _execution_workload_layout(ledger.coordinates, metadata)
    return {
        "source": "read_from" if plan == PLAN_READ_FROM else "generated",
        "read_from": ledger.exports.get(ENV_SWEEP_READ_FROM) or None,
        "kubernetes_mapped_read_from": str(mapped) if mapped else None,
        "write_only_data_dir": write_only_dir or None,
        "layout": layout or None,
        "files_total": _workload_int(metadata, "dataset_files_total"),
        "bytes_total": _workload_int(metadata, "dataset_bytes_total"),
        "treefile_source": _workload_enum(metadata, "treefile_source"),
        "scanned_file_sizes": _scanned_file_sizes(
            next((m for m in metrics if m.treescan_file_count > 0), first)
        ),
        "first_file_bytes": next(
            (
                m.treescan_first_file_bytes
                for m in metrics
                if m.treescan_first_file_bytes
            ),
            None,
        ),
        **_dataset_workload_fields(metadata),
    }


def _rate_object(
    ops: Optional[float], mib_s: Optional[float], elapsed_ms: Optional[int]
) -> dict:
    return {
        "ops_per_s": results_json.round_ops(ops),
        "bytes_per_s": results_json.mib_s_to_bytes_per_s(mib_s),
        "elapsed_ms": elapsed_ms,
    }


def _phase_work(metadata: Optional[Dict[str, str]], phase: str) -> Optional[dict]:
    if metadata is None:
        return None
    return {
        "expected_files": _workload_int(metadata, f"{phase}_expected_files"),
        "completed_files": _workload_int(metadata, f"{phase}_completed_files"),
        "expected_bytes": _workload_int(metadata, f"{phase}_expected_bytes"),
        "completed_bytes": _workload_int(metadata, f"{phase}_completed_bytes"),
    }


def _latency_object(metric: ElbenchoMetrics) -> dict:
    latency = {
        "min": results_json.seconds_to_us(metric.min_lat_sec),
        "avg": results_json.seconds_to_us(metric.avg_lat_sec),
        "max": results_json.seconds_to_us(metric.max_lat_sec),
    }
    for name, label in PERCENTILE_FIELDS:
        seconds = getattr(metric, f"lat_pct_{name}")
        latency[label] = (
            results_json.seconds_to_us(seconds)
            if name in metric.lat_pct_found
            else None
        )
    return latency


def _service_latency(stats: Optional[LatencyStats]) -> Optional[dict]:
    if stats is None:
        return None
    latency = {
        "min": results_json.round_latency_us(stats.min_us),
        "avg": results_json.round_latency_us(stats.avg_us),
        "max": results_json.round_latency_us(stats.max_us),
    }
    for name, label in PERCENTILE_FIELDS:
        latency[label] = results_json.round_latency_us(stats.percentiles_us.get(name))
    return latency


def _rate_spread(spread: Optional[RateSpread], rounder) -> Optional[dict]:
    if spread is None:
        return None
    return {
        "min": rounder(spread.min),
        "avg": rounder(spread.avg),
        "max": rounder(spread.max),
        "min_host": spread.min_host,
        "max_host": spread.max_host,
    }


def services_object(group: Optional[ServiceGroup]) -> Optional[dict]:
    """The results-document "services" object of one phase (None without
    --svcstats data): per-service completion time and IO latency, and the
    per-service ops/s and bytes/s spread."""
    if group is None:
        return None
    return {
        "instances": [
            {
                "host": service.host,
                "elapsed_ms": service.elapsed_ms,
                "latency_us": _service_latency(service.io_latency),
            }
            for service in group.instances
        ],
        "ops_per_s": _rate_spread(group.iops, results_json.round_ops),
        "bytes_per_s": _rate_spread(group.bytes_per_s, results_json.round_bytes_per_s),
    }


def _metric_phase(metric: ElbenchoMetrics, metadata: Optional[Dict[str, str]]) -> dict:
    """Encode one elbencho result phase (the live value is filled later)."""
    phase = metric.operation.lower()
    return {
        "phase": phase,
        "completion_state": _workload_enum(metadata, f"{phase}_completion_state"),
        "elbencho_first": _rate_object(
            metric.iops_first,
            metric.throughput_mib_s_first,
            metric.time_ms_first,
        ),
        "elbencho_last": _rate_object(
            metric.iops_last,
            metric.throughput_mib_s_last,
            metric.time_ms_last,
        ),
        "latency_us": _latency_object(metric),
        "histogram_us": results_json.histogram_columnar(metric.histogram, 1e6),
        "work": _phase_work(metadata, phase),
        "file_size_bytes": metric.file_size_bytes or None,
        "configured_time_limit_s": metric.io_duration_sec or None,
        "command": results_json.command_argv(metric.raw_command or metric.command),
        "services": metric.services,
        "live": None,
    }


def _delete_phase(metadata: Dict[str, str]) -> dict:
    return {
        "phase": PHASE_DELETE,
        "completion_state": _workload_enum(metadata, "delete_completion_state"),
        "work": {
            "expected_files": _workload_int(metadata, "delete_expected_files"),
            "completed_files": _workload_int(metadata, "delete_completed_files"),
            "expected_bytes": None,
            "completed_bytes": None,
        },
        "elapsed_ms": _workload_int(metadata, "delete_elapsed_time_ms"),
    }


def _workload_object(metadata: Optional[Dict[str, str]]) -> Optional[dict]:
    if metadata is None:
        return None
    return {
        "termination_mode": _workload_enum(metadata, "termination_mode"),
        "completion_state": _workload_enum(metadata, "completion_state"),
        "failure_cleanup_state": _workload_enum(metadata, "failure_cleanup_state"),
        "lifecycle_elapsed_ms": _workload_int(metadata, "lifecycle_elapsed_time_ms"),
        "write_elapsed_ms": _workload_int(metadata, "write_elapsed_time_ms"),
        "read_elapsed_ms": _workload_int(metadata, "read_elapsed_time_ms"),
        "write_delete_elapsed_ms": _workload_int(
            metadata, "write_delete_elapsed_time_ms"
        ),
    }


def _expected_phases(plan: str, metadata: Optional[Dict[str, str]]) -> List[str]:
    phases = [p for p in (PHASE_WRITE, PHASE_READ) if plan_runs_phase(plan, p)]
    delete_state = (metadata or {}).get(
        "delete_completion_state", WORKLOAD_NOT_APPLICABLE
    )
    if metadata is not None and delete_state != WORKLOAD_NOT_APPLICABLE:
        phases.append(PHASE_DELETE)
    return phases


def _rate_problems(entry: dict) -> List[dict]:
    """Flag [first] rates the CSV lacked; they are null, never a default zero."""
    first = entry.get("elbencho_first")
    if first is None:
        return []
    missing = [key for key in ("ops_per_s", "bytes_per_s") if first[key] is None]
    if not missing:
        return []
    return [
        results_json.problem(
            results_json.RATES_MISSING,
            "elbencho_first rates missing from the CSV: " + ", ".join(missing),
            entry["phase"],
        )
    ]


def _phase_problems(
    plan: str, metadata: Optional[Dict[str, str]], phases: List[dict]
) -> List[dict]:
    """Report absent expected phases, incomplete phases and absent percentiles."""
    problems = []
    present = {entry["phase"] for entry in phases}
    for phase in _expected_phases(plan, metadata):
        if phase not in present:
            problems.append(
                results_json.problem(
                    results_json.PHASE_MISSING,
                    f"{phase} phase expected by phase plan {plan} has no result",
                    phase,
                )
            )
    for entry in phases:
        if entry.get("completion_state") == WORKLOAD_INCOMPLETE:
            problems.append(
                results_json.problem(
                    results_json.COMPLETION_INCOMPLETE,
                    f"{entry['phase']} phase did not complete all work",
                    entry["phase"],
                )
            )
        problems.extend(_rate_problems(entry))
        missing = [
            label
            for label, value in entry.get("latency_us", {}).items()
            if label.startswith("p") and value is None
        ]
        if missing:
            problems.append(
                results_json.problem(
                    results_json.PERCENTILES_MISSING,
                    "latency percentiles not found in the .out file: "
                    + ", ".join(missing),
                    entry["phase"],
                )
            )
    return problems


def _live_objects(
    pair: Tuple[str, List[ElbenchoMetrics]],
    execution_id: Optional[str],
    data: IoResultsInput,
) -> Tuple[LiveObjects, Optional[str], List[dict]]:
    """Return (live objects, default reason when absent, problems)."""
    base_filename, metrics = pair
    live = data.live
    if live.level == LIVE_LEVEL_NONE:
        return LiveObjects({}, []), LIVE_NOT_REQUESTED, []
    live_path = base_filename + LIVE_SUFFIX
    if not os.path.isfile(live_path):
        return LiveObjects({}, []), LIVE_NOT_CAPTURED, []
    workers_path = os.path.join(
        data.input_dir, "executions", f"{execution_id}.workers.tsv"
    )
    try:
        objects = build_live_objects(
            live_path,
            os.path.relpath(live_path, data.input_dir),
            live.level,
            live.configured_interval_ms,
            phase_contexts(metrics),
            (live.shortfall_percent, live.min_slow_windows),
            live.selection_limits,
            live.sidecar_dir,
            live.sidecar_group + (execution_id or os.path.basename(base_filename)),
            execution_id,
            load_workers_tsv(workers_path) if execution_id else None,
        )
    except LiveCSVError as exc:
        detail = f"live CSV could not be analyzed: {exc}"
        return (
            LiveObjects({}, []),
            LIVE_UNREADABLE,
            [results_json.problem(results_json.LIVE_CSV_UNREADABLE, detail)],
        )
    return objects, LIVE_NOT_CAPTURED, []


def _results_object(
    ledger: LedgerExecution,
    pair: Tuple[str, List[ElbenchoMetrics]],
    metadata: Optional[Dict[str, str]],
    data: IoResultsInput,
) -> Tuple[dict, List[dict]]:
    objects, reason, problems = _live_objects(pair, ledger.execution_id, data)
    base_filename, metrics = pair
    phases = [
        _metric_phase(metric, metadata)
        for metric in sorted(
            metrics, key=lambda m: PHASE_ORDER.index(m.operation.lower())
        )
    ]
    attached, additional = objects.split({entry["phase"] for entry in phases})
    for entry in phases:
        entry["live"] = attached.get(entry["phase"]) or null_live(reason or "")
    plan = phase_plan(ledger.exports)
    if PHASE_DELETE in _expected_phases(plan, metadata):
        phases.append(_delete_phase(metadata or {}))
    problems = _phase_problems(plan, metadata, phases) + problems
    return {
        "datestamp": _datestamp(base_filename) or None,
        "phases": phases,
        "additional_live_domains": additional,
        "workload": _workload_object(metadata),
    }, problems


def _result_files(base_filename: str, input_dir: str) -> List[dict]:
    records = []
    for extension in RESULT_EXTENSIONS:
        path = base_filename + extension
        if os.path.isfile(path):
            relative = os.path.relpath(path, input_dir)
            records.append(results_json.file_record(path, relative))
    return sorted(records, key=lambda record: record["path"])


def _entry_state(problems: List[dict]) -> str:
    gating = {
        results_json.PHASE_MISSING,
        results_json.COMPLETION_INCOMPLETE,
        results_json.PERCENTILES_MISSING,
        results_json.RATES_MISSING,
    }
    return (
        STATE_PARTIAL
        if any(item["code"] in gating for item in problems)
        else STATE_COMPLETE
    )


def _execution_entry(
    ledger: LedgerExecution,
    pair: Optional[Tuple[str, List[ElbenchoMetrics]]],
    metadata: Optional[Dict[str, str]],
    data: IoResultsInput,
) -> dict:
    """Build one fragment execution entry (see the results contract)."""
    coordinates, key = io_coordinates(ledger)
    base_filename, metrics = pair if pair else ("", [])
    entry: Dict[str, Any] = {
        "execution_id": ledger.execution_id,
        "coordinates": coordinates,
        "coordinate_key": key,
        "dataset": _dataset_object(ledger, data.env, metadata, metrics),
        "producer_version": None,
        "elbencho_version": None,
        "result_state": STATE_MISSING,
        "problems": [],
        "result_files": [],
        "results": None,
    }
    coords = ledger.coordinates
    if not data.filters.allows(
        coords.nodes, coords.io_size, coords.threads, coords.io_depth
    ):
        entry["result_state"] = STATE_NOT_REPORTED
        return entry
    if pair is None:
        return entry
    entry["result_files"] = _result_files(base_filename, data.input_dir)
    if not metrics:
        entry["result_state"] = STATE_UNPARSEABLE
        entry["problems"] = [
            results_json.problem(
                results_json.PHASE_UNPARSEABLE,
                "result files exist but no phase could be parsed",
            )
        ]
        return entry
    entry["producer_version"] = recorded_result_version(base_filename + ".out")
    entry["elbencho_version"] = next(
        (metric.elbencho_version for metric in metrics if metric.elbencho_version),
        None,
    )
    entry["results"], entry["problems"] = _results_object(
        ledger, (base_filename, metrics), metadata, data
    )
    entry["result_state"] = _entry_state(entry["problems"])
    return entry


def _pair_key_from_name(base_filename: str) -> Optional[Tuple[int, str, int, int]]:
    params = parse_benchmark_filename(os.path.basename(base_filename))
    if params is None:
        return None
    return _execution_coordinate_key(
        params["nodes"], params["io_size"], params["threads"], params["io_depth"]
    )


def _match_pairs(
    ledger: List[LedgerExecution], pairs: Iterable[str]
) -> Tuple[Dict[str, str], List[str]]:
    """Map execution_id -> base_filename (newest datestamp wins) and the leftovers."""
    by_key = {
        _execution_coordinate_key(
            item.coordinates.nodes,
            item.coordinates.io_size,
            item.coordinates.threads,
            item.coordinates.io_depth,
        ): item.execution_id
        for item in ledger
    }
    matched: Dict[str, str] = {}
    unmatched: List[str] = []
    for base_filename in sorted(pairs, key=lambda name: (_datestamp(name), name)):
        identifier = by_key.get(_pair_key_from_name(base_filename))
        if identifier is None:
            unmatched.append(base_filename)
            continue
        if identifier in matched:
            unmatched.append(matched[identifier])
        matched[identifier] = base_filename
    return matched, sorted(unmatched)


def _datestamp(base_filename: str) -> str:
    params = parse_benchmark_filename(os.path.basename(base_filename))
    return params["datestamp"] if params else ""


# env_used.yaml flags (setting, ledger export) that stand in for the ledger.
_ENV_USED_LEDGER_FLAGS = (
    ("ELBENCHO_SINGLE_BIG_FILE", "ELBENCHO_SINGLE_BIG_FILE"),
    ("ELBENCHO_ALL_NODES_ACCESS_ALL_DATA", "ELBENCHO_ALL_NODES_ACCESS_ALL_DATA"),
    ("run_to_completion_option", "run_to_completion"),
)


def _synthetic_ledger(
    base_filename: str, metrics: List[ElbenchoMetrics], env: dict
) -> Optional[LedgerExecution]:
    """Describe a result pair that matches no ledger execution."""
    params = parse_benchmark_filename(os.path.basename(base_filename))
    if params is None:
        return None
    coordinates = ExecutionCoordinates(
        params["nodes"],
        params["io_size"],
        params["threads"],
        params["io_depth"],
        str(env.get("ELBENCHO_FILE_LAYOUT") or ""),
    )
    return LedgerExecution(None, coordinates, _synthetic_exports(metrics, env))


def _synthetic_exports(metrics: List[ElbenchoMetrics], env: dict) -> Dict[str, str]:
    """Ledger exports implied by a pre-batch pair's metrics and env_used.yaml."""
    operations = {metric.operation.upper() for metric in metrics}
    exports = {
        export: "1"
        for setting, export in _ENV_USED_LEDGER_FLAGS
        if str(env.get(setting)) == "1"
    }
    exports["dio_or_bio"] = "dio"
    if metrics:
        exports["dio_or_bio"] = "dio" if metrics[0].direct_io else "bio"
    if operations == {"WRITE"}:
        exports["ELBENCHO_SWEEP_WRITE_ONLY"] = "1"
    if metrics and all(metric.random_io for metric in metrics):
        exports["use_random"] = "1"
    if operations == {"READ"}:
        read_from = next(
            (m.sweep_read_from_path for m in metrics if m.sweep_read_from_path),
            env.get("sweep_read_from"),
        )
        exports[ENV_SWEEP_READ_FROM] = str(read_from or "unknown")
    return exports


def _unpaired_live_paths(data: IoResultsInput) -> List[str]:
    """Live CSVs of the input directory without a result pair, filtered."""
    paths = []
    paired = set(data.bases)
    for path in sorted(glob.glob(os.path.join(data.input_dir, "*" + LIVE_SUFFIX))):
        base_filename = path[: -len(LIVE_SUFFIX)]
        params = parse_benchmark_filename(os.path.basename(base_filename))
        if params is None or base_filename in paired:
            continue
        if data.filters.allows(
            params["nodes"], params["io_size"], params["threads"], params["io_depth"]
        ):
            paths.append(path)
    return paths


def _unpaired_live(path: str, data: IoResultsInput) -> Tuple[List[dict], List[dict]]:
    """Every domain of one unpaired live CSV, or a diagnostic when unreadable."""
    live = data.live
    try:
        built = build_live_objects(
            path,
            os.path.relpath(path, data.input_dir),
            live.level,
            live.configured_interval_ms,
            {},
            (live.shortfall_percent, live.min_slow_windows),
            live.selection_limits,
            live.sidecar_dir,
            None,
            None,
            None,
        )
    except LiveCSVError as exc:
        detail = f"live CSV could not be analyzed: {exc}"
        return [], [results_json.problem(results_json.LIVE_CSV_UNREADABLE, detail)]
    return built.split(())[1], []


# (ledger execution, or None for a pair without one; base filename of the
# result pair to parse, if any; workload metadata).
PlannedExecution = Tuple[
    Optional[LedgerExecution], Optional[str], Optional[Dict[str, str]]
]


def _plan_io_executions(data: IoResultsInput) -> List[PlannedExecution]:
    """One plan per fragment execution entry; nothing is parsed yet."""
    ledger = load_io_ledger(data.input_dir)
    workloads = load_execution_workloads(data.input_dir)
    matched, unmatched = _match_pairs(ledger, data.bases)
    planned: List[PlannedExecution] = []
    for item in ledger:
        coords = item.coordinates
        key = _execution_coordinate_key(
            coords.nodes, coords.io_size, coords.threads, coords.io_depth
        )
        metadata = workloads[key][1] if key in workloads else None
        base_filename = matched.get(item.execution_id)
        if not data.filters.allows(
            coords.nodes, coords.io_size, coords.threads, coords.io_depth
        ):
            base_filename = None  # reported as not_reported, never parsed
        planned.append((item, base_filename, metadata))
    for base_filename in unmatched:
        params = parse_benchmark_filename(os.path.basename(base_filename))
        # Without a ledger the pairs are the executions: one the filters
        # remove is parsed too (for its coordinates), then not_reported.
        if params is not None and (
            not ledger
            or data.filters.allows(
                params["nodes"],
                params["io_size"],
                params["threads"],
                params["io_depth"],
            )
        ):
            planned.append((None, base_filename, None))
    return planned


def _parse_result_pair(base_filename: str) -> List[ElbenchoMetrics]:
    """Parse one .csv/.out pair; a failure leaves it without phases."""
    try:
        return parse_elbencho_files(base_filename)
    except Exception as e:  # pylint: disable=broad-exception-caught
        eprint(f"Error parsing {base_filename}: {e}")
        return []


def _execution_task(planned: PlannedExecution, data: IoResultsInput) -> Optional[dict]:
    """Pool task: parse one result pair into its entry, live objects and sidecars."""
    ledger, base_filename, metadata = planned
    metrics = _parse_result_pair(base_filename) if base_filename else []
    if ledger is None:
        ledger = _synthetic_ledger(base_filename or "", metrics, data.env)
        if ledger is None:
            return None
    pair = (base_filename, metrics) if base_filename else None
    return _execution_entry(ledger, pair, metadata, data)


def _io_fragment(
    executions: List[Optional[dict]], unpaired: List[Tuple[List[dict], List[dict]]]
) -> dict:
    return {
        "fragment_version": results_json.FRAGMENT_VERSION,
        "kind": "io",
        "executions": [entry for entry in executions if entry is not None],
        "unpaired_live": [item for objects, _ in unpaired for item in objects],
        "diagnostics": [item for _, problems in unpaired for item in problems],
    }


def _io_tasks(
    data: IoResultsInput, pool: Executor
) -> Tuple[List[Future], List[Future]]:
    """Submit one pool task per execution entry and per unpaired live CSV.

    Each task parses only its own result pair, never the whole input.
    """
    slim = replace(data, bases=[])
    entries = [
        pool.submit(captured, _execution_task, planned, slim)
        for planned in _plan_io_executions(data)
    ]
    unpaired = []
    if data.live.level != LIVE_LEVEL_NONE:
        unpaired = [
            pool.submit(captured, _unpaired_live, path, slim)
            for path in _unpaired_live_paths(data)
        ]
    return entries, unpaired


def build_io_fragment(data: IoResultsInput, pool: Optional[Executor] = None) -> dict:
    """Build the fragment (one entry per ledger execution plus unmatched pairs)."""
    entries, unpaired = _io_tasks(data, pool or InlineExecutor())
    return _io_fragment(
        [replay(task) for task in entries], [replay(task) for task in unpaired]
    )


def _report_output_dir(args: argparse.Namespace) -> str:
    """Directory that receives plots, report.txt and the results document."""
    return args.output_dir or (args.input_dirs[0] if args.input_dirs else ".")


def _configured_interval_ms(env: dict) -> Optional[int]:
    try:
        value = int(str(env.get(ENV_LIVEINT, "")).strip())
    except ValueError:
        return None
    return value if value > 0 else None


def _live_request(
    args: argparse.Namespace, env: dict, output_dir: str, sidecar_group: str = ""
) -> LiveRequest:
    sidecar_dir = getattr(args, "results_live_dir", None) or os.path.join(
        output_dir, RESULTS_LIVE_DIRNAME
    )
    return LiveRequest(
        level=getattr(args, "live_detail", "full"),
        shortfall_percent=args.client_shortfall_percent,
        min_slow_windows=args.client_min_slow_windows,
        selection_limits=(
            args.client_max_timeseries_lines,
            args.client_max_heatmap_rows,
        ),
        sidecar_dir=sidecar_dir,
        configured_interval_ms=_configured_interval_ms(env),
        sidecar_group=sidecar_group,
    )


def _generator_options(args: argparse.Namespace) -> dict:
    return {
        "live_detail": getattr(args, "live_detail", "full"),
        "shortfall_percent": args.client_shortfall_percent,
        "min_slow_windows": args.client_min_slow_windows,
        "client_max_timeseries_lines": args.client_max_timeseries_lines,
        "client_max_heatmap_rows": args.client_max_heatmap_rows,
        "no_dual_y_axis": bool(args.no_dual_y_axis),
        "only_nodes": args.only_nodes or None,
        "only_threads": args.only_threads or None,
        "only_sizes": args.only_sizes or None,
        "only_iodepths": args.only_iodepths or None,
        "kind": "io",
    }


@dataclass(frozen=True)
class IoPublish:
    """How the raw run publishes its document and report.html."""

    comparisons: Optional[List[dict]] = None
    selection: Optional[results_json.ReportSelection] = None


def _start_io_results(
    args: argparse.Namespace,
    inputs: List[IoResultsInput],
    pool: Executor,
    publish: IoPublish = IoPublish(),
) -> Callable[[], Tuple[dict, int]]:
    """Submit the document's parse tasks; the returned call assembles it.

    That call writes the fragment, or the document and report.html, and
    returns the document (also assembled for a fragment, to render from) and
    the exit status.
    """
    live = inputs[0].live
    if not getattr(args, "results_fragment", None) and live.sidecar_dir:
        # A batch clears its shared sidecar directory itself.
        results_json.clear_live_sidecars(Path(live.sidecar_dir))
    started = [(data, *_io_tasks(data, pool)) for data in inputs]
    return partial(_finish_io_results, args, started, publish)


def _finish_io_results(
    args: argparse.Namespace,
    started: List[Tuple[IoResultsInput, List[Future], List[Future]]],
    publish: IoPublish,
) -> Tuple[dict, int]:
    """Assemble the document from its parse tasks and write it (see above)."""
    inputs = [data for data, _, _ in started]
    fragments = [
        _io_fragment(
            [replay(task) for task in entries], [replay(task) for task in unpaired]
        )
        for _, entries, unpaired in started
    ]
    live = inputs[0].live
    live_dir = (
        Path(live.sidecar_dir) if live.level == "full" and live.sidecar_dir else None
    )
    document = results_json.assemble_inputs_document(
        [(data.input_dir, fragment) for data, fragment in zip(inputs, fragments)],
        live_dir,
        results_json.generator_block(
            ["utils/extract-elbencho.py", *sys.argv[1:]], _generator_options(args)
        ),
    )
    fragment_path = getattr(args, "results_fragment", None)
    if fragment_path:
        results_json.write_fragment(fragments[0], fragment_path)
        return document, 0
    results_json.publish_document(
        document,
        os.path.join(_report_output_dir(args), RESULTS_DEFAULT_FILENAME),
        publish.comparisons,
        publish.selection,
    )
    incomplete = getattr(
        args, "require_complete", False
    ) and not results_json.document_is_complete(document)
    return document, EXIT_INCOMPLETE if incomplete else 0


def _load_input_environments(input_dirs: List[str]) -> Dict[str, dict]:
    """Read each input directory's env_used.yaml once, keyed by the given path."""
    return {input_dir: load_env_used_yaml(input_dir) for input_dir in input_dirs}


def _target_sources(
    environments: Dict[str, dict],
) -> List[Tuple[str, Union[StorageTarget, str, None]]]:
    """Label every report input with its storage target, or None when unknown."""
    return [
        (input_dir, storage_target_from_env(env))
        for input_dir, env in environments.items()
    ]


# --- Rendering from the results document --------------------------------------

NO_TEXT_REPORT = "No text report produced"


@dataclass(frozen=True)
class RenderRequest:
    """Which groups and executions of a document a report shows, and how."""

    filters: ReportFilters
    live: LiveReportOptions
    no_dual_y_axis: bool
    groups: Optional[FrozenSet[str]] = None
    # Capped by the document's own level (effective_live_detail).
    live_detail: Optional[str] = None


@dataclass(frozen=True)
class LiveRender:
    """One live CSV's domains: (live object, sidecar path; None below full)."""

    metadata: LiveFileMetadata
    domains: List[Tuple[dict, Optional[str]]]


def _render_groups(document: dict, request: RenderRequest) -> List[dict]:
    return [
        group
        for group in document["groups"]
        if group["kind"] == "io"
        and (request.groups is None or group["group_id"] in request.groups)
    ]


def _reported_executions(document: dict) -> Dict[str, List[dict]]:
    """Executions with results, by group (filters are applied by the caller)."""
    by_group: Dict[str, List[dict]] = defaultdict(list)
    for execution in document["executions"]:
        if execution.get("results") and execution["result_state"] != (
            STATE_NOT_REPORTED
        ):
            by_group[execution["group_id"]].append(execution)
    return by_group


def _coordinates_allowed(filters: ReportFilters, coordinates: dict) -> bool:
    return filters.allows(
        coordinates["nodes"],
        coordinates["io_size_spec"],
        coordinates["threads_per_node"],
        coordinates["io_depth"],
    )


def _seconds(value_us: Optional[float]) -> float:
    return (value_us or 0.0) / 1e6


def _execution_datestamp(execution: dict) -> str:
    """The run's datestamp; a schema 1.0 document has it only in file names."""
    datestamp = execution["results"].get("datestamp")
    if datestamp is not None:
        return datestamp
    for record in execution.get("result_files") or []:
        name = re.sub(RESULT_EXT_RE, "", os.path.basename(record["path"]))
        params = parse_benchmark_filename(name)
        if params is not None:
            return params["datestamp"]
    return ""


def _phase_file_size(phase: dict, settings: dict) -> int:
    """The phase's file size; schema 1.0 lacks it: the command's --size, else
    ELBENCHO_FILE_SIZE."""
    if "file_size_bytes" in phase:
        return phase["file_size_bytes"] or 0
    argv = phase.get("command") or []
    for flag, value in zip(argv, argv[1:]):
        if flag in ("-s", "--size"):
            return fs_coordinates.elbencho_size_bytes(value) or 0
    size = str(settings.get("ELBENCHO_FILE_SIZE") or "")
    return fs_coordinates.elbencho_size_bytes(size) or 0


def _phase_metric(
    execution: dict, phase: dict, result_dir: str, settings: dict
) -> ElbenchoMetrics:
    """The table row of one write or read phase of a document execution."""
    coords = execution["coordinates"]
    dataset = execution["dataset"] or {}
    first, last = phase["elbencho_first"], phase["elbencho_last"]
    latency = phase["latency_us"]
    mib_s = (first["bytes_per_s"] or 0) / 1048576
    scanned = dataset.get("scanned_file_sizes") or {}
    histogram = phase["histogram_us"]
    return ElbenchoMetrics(
        nodes=coords["nodes"],
        io_size=coords["io_size_spec"],
        threads=coords["threads_per_node"],
        io_depth=coords["io_depth"],
        operation=phase["phase"].upper(),
        datestamp=_execution_datestamp(execution),
        is_multi_node=False,
        command="",
        file_size_bytes=_phase_file_size(phase, settings),
        direct_io=int(bool(coords["direct_io"])),
        random_io=int(coords.get(f"{phase['phase']}_access") == "random"),
        iops=first["ops_per_s"] or 0.0,
        throughput_mib_s=mib_s,
        throughput_mb_s=normalize_throughput_to_mb(mib_s),
        throughput_gbps=mib_to_gbps(mib_s),
        min_lat_sec=_seconds(latency["min"]),
        avg_lat_sec=_seconds(latency["avg"]),
        max_lat_sec=_seconds(latency["max"]),
        lat_pct_1=_seconds(latency["p1"]),
        lat_pct_50=_seconds(latency["p50"]),
        lat_pct_75=_seconds(latency["p75"]),
        lat_pct_99=_seconds(latency["p99"]),
        io_duration_sec=phase["configured_time_limit_s"] or 0,
        phase_wall_duration_ms=last["elapsed_ms"] or 0,
        phase_first_duration_ms=first["elapsed_ms"] or 0,
        time_ms_first=first["elapsed_ms"],
        time_ms_last=last["elapsed_ms"],
        write_only_data_dir=dataset.get("write_only_data_dir") or "",
        sweep_read_from_path=dataset.get("read_from") or "",
        treescan_file_count=scanned.get("count", 0),
        treescan_avg_bytes=scanned.get("avg_bytes", 0),
        treescan_min_bytes=scanned.get("min_bytes", 0),
        treescan_max_bytes=scanned.get("max_bytes", 0),
        treescan_first_file_bytes=dataset.get("first_file_bytes") or 0,
        result_dir=result_dir,
        histogram={
            bucket / 1e6: count
            for bucket, count in zip(histogram["buckets_us"], histogram["counts"])
        },
        elbencho_version=execution.get("elbencho_version"),
        services=phase.get("services"),
    )


def _tsv(value: Any, missing: str = WORKLOAD_NULL) -> str:
    """A workload.tsv value as recorded (null, or pending for dataset totals)."""
    return missing if value is None else str(value)


def _apply_document_workload(metric: ElbenchoMetrics, execution: dict) -> None:
    """Set the Workload/Lifecycle line fields from the execution's workload.

    Fields that schema 1.0 lacks are reported as not recorded.
    """
    results, dataset = execution["results"], execution["dataset"] or {}
    workload = results["workload"]
    if workload is None or not dataset.get("layout"):
        return
    delete = next((p for p in results["phases"] if p["phase"] == PHASE_DELETE), None)
    work = (delete or {}).get("work") or {}
    files = dataset.get("files_per_node") or {}
    reader = dataset.get("reader") or {}
    values = {
        "workload_layout": dataset["layout"],
        "dataset_count_source": _tsv(dataset.get("count_source")),
        "treefile_source": _tsv(dataset.get("treefile_source")),
        "requested_files_per_node": _tsv(files.get("requested")),
        "effective_files_per_node": _tsv(files.get("effective")),
        "dataset_files_total": _tsv(dataset.get("files_total"), "pending"),
        "dataset_bytes_total": _tsv(dataset.get("bytes_total"), "pending"),
        "reader_nodes": _tsv(reader.get("nodes")),
        "reader_threads_per_node": _tsv(reader.get("threads_per_node")),
        "reader_iodepth": _tsv(reader.get("io_depth")),
        "write_elapsed_time_ms": _tsv(workload.get("write_elapsed_ms")),
        "read_elapsed_time_ms": _tsv(workload.get("read_elapsed_ms")),
        "delete_expected_files": _tsv(work.get("expected_files")),
        "delete_completed_files": _tsv(work.get("completed_files")),
        "delete_elapsed_time_ms": _tsv((delete or {}).get("elapsed_ms")),
        "delete_completion_state": _tsv(
            delete.get("completion_state") if delete else WORKLOAD_NOT_APPLICABLE
        ),
        "write_delete_elapsed_time_ms": _tsv(workload.get("write_delete_elapsed_ms")),
        "lifecycle_elapsed_time_ms": _tsv(workload.get("lifecycle_elapsed_ms")),
        "completion_state": _tsv(workload.get("completion_state")),
        "failure_cleanup_state": _tsv(workload.get("failure_cleanup_state")),
    }
    for name, value in values.items():
        setattr(metric, name, value)


def _group_result_dir(document: dict, group: dict) -> str:
    """The directory that identifies a group's runs (matches its live CSVs)."""
    root = document["batch"]["root"]
    return os.path.normpath(os.path.join(root, group["output_relative"]))


def document_io_metrics(
    document: dict, groups: List[dict], filters: ReportFilters
) -> Tuple[List[ElbenchoMetrics], List[str], bool]:
    """Table rows, their producer versions, and whether any precede filtering."""
    reported = _reported_executions(document)
    metrics: List[ElbenchoMetrics] = []
    versions: List[str] = []
    had_metrics = False
    for group in groups:
        rows = _group_metric_rows(document, group, reported.get(group["group_id"], []))
        had_metrics = had_metrics or bool(rows)
        for execution, metric in rows:
            if _coordinates_allowed(filters, execution["coordinates"]):
                metrics.append(metric)
                versions.append(execution.get("producer_version") or UNKNOWN_VERSION)
    return metrics, versions, had_metrics


def _group_metric_rows(
    document: dict, group: dict, executions: List[dict]
) -> List[Tuple[dict, ElbenchoMetrics]]:
    """(execution, table row) of each write and read phase of one group."""
    result_dir = _group_result_dir(document, group)
    settings = group.get("settings") or {}
    rows = [
        (execution, _phase_metric(execution, phase, result_dir, settings))
        for execution in executions
        for phase in execution["results"]["phases"]
        if phase["phase"] in (PHASE_WRITE, PHASE_READ)
    ]
    group_metrics = [metric for _, metric in rows]
    multi_node = any(metric.nodes > 1 for metric in group_metrics)
    for metric in group_metrics:
        metric.is_multi_node = multi_node
    apply_env_used_to_metrics(settings, group_metrics)
    for execution, metric in rows:
        _apply_document_workload(metric, execution)
    return rows


def _execution_lives(results: dict) -> List[dict]:
    """Every analyzed live domain of one execution."""
    # The phase's final per-service results ride along under SERVICES_KEY so
    # the client summaries can join them to each client.
    attached = [
        {**phase["live"], SERVICES_KEY: phase.get("services")}
        for phase in results["phases"]
        if isinstance(phase.get("live"), dict) and "domain" in phase["live"]
    ]
    return attached + list(results.get("additional_live_domains") or [])


def _live_file_metadata(path: str, name_prefix: str = "") -> Optional[LiveFileMetadata]:
    params = parse_benchmark_filename(os.path.basename(path)[: -len(LIVE_SUFFIX)])
    if params is None:
        return None
    return LiveFileMetadata(
        path=path,
        io_size=params["io_size"],
        nodes=params["nodes"],
        threads=params["threads"],
        io_depth=params["io_depth"],
        datestamp=params["datestamp"],
        name_prefix=name_prefix,
    )


def _sidecar_file(loaded: LoadedDocument, live: dict) -> Optional[str]:
    """The live object's ``full`` sidecar, or None below full."""
    ref = live.get("client_series")
    if not isinstance(ref, dict) or "sha256" not in ref:
        return None
    return str(sidecar_path(loaded, ref))


@dataclass
class _LiveSelection:
    """Live objects by live CSV; whether any precede filtering; how many
    selected live CSVs could not be analyzed."""

    by_source: DefaultDict[str, List[dict]] = field(
        default_factory=lambda: defaultdict(list)
    )
    found: bool = False
    unreadable: int = 0


def _unreadable_live(execution: dict) -> bool:
    return any(
        item["code"] == results_json.LIVE_CSV_UNREADABLE
        for item in execution["problems"]
    )


def _select_group_lives(
    group: dict, executions: List[dict], filters: ReportFilters, selection
) -> None:
    """Add one group's live objects to ``selection``."""
    for execution in executions:
        allowed = _coordinates_allowed(filters, execution["coordinates"])
        lives = _execution_lives(execution["results"])
        unreadable = _unreadable_live(execution)
        selection.found = selection.found or bool(lives) or unreadable
        if not allowed:
            continue
        selection.unreadable += unreadable
        for live in lives:
            selection.by_source[live["source"]["path"]].append(live)
    for live in group.get("unpaired_live") or []:
        selection.found = True
        metadata = _live_file_metadata(live["source"]["path"])
        if metadata is not None and filters.allows(
            metadata.nodes, metadata.io_size, metadata.threads, metadata.io_depth
        ):
            selection.by_source[live["source"]["path"]].append(live)


def document_live_renders(
    loaded: LoadedDocument,
    groups: List[dict],
    filters: ReportFilters,
    level: str = LIVE_LEVEL_FULL,
) -> Tuple[List[LiveRender], _LiveSelection]:
    """Live CSVs to render, in input order, and what was selected, as a raw
    run at live detail ``level`` would."""
    document = loaded.data
    reported = _reported_executions(document)
    renders: List[LiveRender] = []
    selection = _LiveSelection()
    if level == LIVE_LEVEL_NONE:
        return renders, selection
    full = level == LIVE_LEVEL_FULL
    root = document["batch"]["root"]
    # Like the sidecars: several input directories share one output directory
    # (a batch renders each group into its own). By the document, not the
    # --groups selection, so a group's names never depend on what else is shown.
    several = not is_batch_document(document) and (
        sum(group["kind"] == "io" for group in document["groups"]) > 1
    )
    for group in groups:
        selection.by_source.clear()
        _select_group_lives(
            group, reported.get(group["group_id"], []), filters, selection
        )
        prefix = f"{group['group_id']}." if several else ""
        for source in sorted(selection.by_source, key=natural_key):
            metadata = _live_file_metadata(
                os.path.normpath(os.path.join(root, source)), prefix
            )
            if metadata is None:
                continue
            domains = sorted(
                (
                    (live, _sidecar_file(loaded, live) if full else None)
                    for live in selection.by_source[source]
                ),
                key=lambda item: live_domain_key(item[0]),
            )
            renders.append(LiveRender(metadata, domains))
    return renders, selection


def _document_window_summary(label: str, window: Optional[dict]):
    if window is None:
        return None
    jain = window["jain"]
    return WindowSummary(
        label=label,
        window_ms=window["window_ms"],
        windows=window["windows"],
        jain_min=jain["min"],
        jain_p10=jain["p10"],
        jain_p50=jain["p50"],
        jain_min_at_ms=window["jain_min_at_ms"],
        share_below_0_95=window["share_below_0_95"],
        min_over_median_p10=window["min_over_median_p10"],
        floor_p50=window["floor_p50"],
    )


def _document_class_counts(live: dict) -> Dict[str, int]:
    summary = live["clients_summary"]
    column = summary["columns"].index("class")
    counts = {name: 0 for name in CLASS_ORDER}
    for row in summary["rows"]:
        if row[column] in counts:
            counts[row[column]] += 1
    return counts


def _document_latency(latency: dict) -> LatencySummary:
    """A saved latency object; 1.x lacks ``max_per_io`` (max is an interval mean)."""
    summary = LatencySummary(
        **{item.name: latency.get(item.name) for item in fields(LatencySummary)}
    )
    return replace(summary, max_per_io=bool(latency.get("max_per_io")))


def _document_fairness(live: dict, options: LiveReportOptions) -> LiveFairness:
    """A live object's fairness summary, without its per-client series."""
    steady = document_steady(live, options.shortfall_percent, options.min_slow_windows)
    latency = live.get("latency")
    windows = live.get("fairness") or {}
    return LiveFairness(
        steady.window,
        steady.interval_ms,
        (None if latency is None else _document_latency(latency)),
        {
            label: window_length_intervals(
                WINDOW_SECONDS.get(label, 0.0), steady.interval_ms
            )
            * steady.interval_ms
            for label in WINDOW_LABELS
        },
        {
            label: _document_window_summary(label, windows.get(label))
            for label in WINDOW_LABELS
        },
        _document_class_counts(live),
    )


def _render_live_summary(
    metadata: LiveFileMetadata,
    live: dict,
    output_dir: str,
    options: LiveReportOptions,
) -> LiveFairness:
    """Below full detail: the aggregate plot and the stored fairness summary."""
    steady = document_steady(live, options.shortfall_percent, options.min_slow_windows)
    path = plot_aggregate_timeseries(
        metadata, document_aggregate_domain(live), steady, output_dir
    )
    if path:
        eprint(f"Generated live aggregate plot: {path}")
    return _document_fairness(live, options)


def _render_live_domain(
    metadata: LiveFileMetadata,
    live: dict,
    sidecar: Optional[str],
    output_dir: str,
    options: LiveReportOptions,
) -> LiveFairness:
    """Write one domain's live reports and return its fairness summary."""
    if sidecar is None:
        return _render_live_summary(metadata, live, output_dir, options)
    try:
        analysis, domain = analyze_document_live(live, sidecar, metadata)
    except ValueError as exc:  # also ResultsDocumentError
        eprint(f"Cannot replay live sidecar {sidecar}: {exc}")
        return _render_live_summary(metadata, live, output_dir, options)
    if domain is None:
        raise ValueError(f"{sidecar} has no {live_domain_key(live).label} rows")
    steady = analyze_steady(
        analysis,
        domain,
        document_phase_context(live),
        live["configured_interval_ms"],
        options.shortfall_percent,
        options.min_slow_windows,
    )
    _report_live_domain(
        analysis,
        metadata,
        domain.key,
        domain,
        steady,
        output_dir,
        options,
        live.get(SERVICES_KEY),
    )
    return LiveFairness.of(steady)


def _live_render_task(
    render: LiveRender, output_dir: str, options: LiveReportOptions
) -> Tuple[bool, List[Tuple[LiveFileMetadata, LiveDomainKey, LiveFairness]]]:
    """Pool task: write one live CSV's reports; return success and fairness."""
    fairness: List[Tuple[LiveFileMetadata, LiveDomainKey, LiveFairness]] = []
    try:
        for live, sidecar in render.domains:
            steady = _render_live_domain(
                render.metadata, live, sidecar, output_dir, options
            )
            key = live_domain_key(live)
            # Phases such as SYNC move no data and have no aggregate CSV row.
            if live.get("phase_context") is not None or key.phase in ("WRITE", "READ"):
                fairness.append((render.metadata, key, steady))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        eprint(f"Error reporting live CSV {render.metadata.path}: {exc}")
        traceback.print_exc()
        return False, []
    eprint(f"Rendered live CSV: {render.metadata.path}")
    return True, fairness


def _split_live_fairness(
    fairness: List[Tuple[LiveFileMetadata, LiveDomainKey, LiveFairness]],
    metrics: List[ElbenchoMetrics],
) -> Tuple[Dict[LiveRowKey, LiveFairness], List[str]]:
    """Domains shown under a terminal table row, and lines for all others."""
    row_keys = {live_row_key(metric, metric.operation) for metric in metrics}
    live: Dict[LiveRowKey, LiveFairness] = {}
    lines: List[str] = []
    for metadata, domain_key, steady in fairness:
        key = live_row_key(metadata, domain_key.phase)
        plain = not domain_key.mix_type and not domain_key.occurrence
        if plain and key in row_keys:
            live[key] = steady
        else:
            lines.append(
                format_live_fairness_line(metadata.stem, domain_key.label, steady)
            )
    return live, lines


def _render_problem(
    rendered: Tuple[int, int], had_metrics: bool, had_lives: bool
) -> Optional[str]:
    """Why a report has nothing to show, or None."""
    metrics, lives = rendered
    if not had_metrics and not had_lives:
        return "No metrics found"
    if had_metrics and not metrics:
        return "Filters matched no aggregate metrics"
    if had_lives and not lives:
        return "Filters matched no live CSV files"
    return None


def start_document_render(
    loaded: LoadedDocument,
    output_dir: str,
    request: RenderRequest,
    target_label: str,
    pool: Executor,
) -> Optional[Callable[[], int]]:
    """Submit the plots and live reports of a document's IO groups.

    The returned call prints the tables (and writes report.txt) and returns
    the exit status. None, after an error message, when there is nothing to
    report.
    """
    groups = _render_groups(loaded.data, request)
    metrics, versions, had_metrics = document_io_metrics(
        loaded.data, groups, request.filters
    )
    lives, selection = document_live_renders(
        loaded,
        groups,
        request.filters,
        effective_live_detail(loaded.data, request.live_detail),
    )
    attempted = len(lives) + selection.unreadable
    eprint(f"Reporting {len(metrics)} metrics and {attempted} live CSV files")
    problem = _render_problem((len(metrics), attempted), had_metrics, selection.found)
    if problem:
        eprint(f"ERROR: {problem}")
        return None
    os.makedirs(output_dir, exist_ok=True)
    if any(sidecar is None for render in lives for _, sidecar in render.domains):
        eprint(
            "Live detail is below full: live client plots and summaries are omitted."
        )
    live_tasks = [
        pool.submit(captured, _live_render_task, render, output_dir, request.live)
        for render in lives
    ]
    plots = (
        pool.submit(captured, plot_metrics, metrics, output_dir, request.no_dual_y_axis)
        if metrics
        else None
    )

    def finish() -> int:
        fairness: List[Tuple[LiveFileMetadata, LiveDomainKey, LiveFairness]] = []
        successful = 0
        for task in live_tasks:
            reported, entries = replay(task)
            successful += reported
            fairness.extend(entries)
        live, fairness_lines = _split_live_fairness(fairness, metrics)
        if metrics:
            mirror_stdout_to_file(
                os.path.join(output_dir, REPORT_TXT_FILENAME),
                with_versions(print_terminal_table, versions, target=target_label),
                metrics,
                live,
            )
        if plots is not None:
            replay(plots)
            eprint(f"Generated plots saved in {output_dir}")
        emit_live_fairness(fairness_lines, output_dir)
        if attempted and not successful:
            eprint("ERROR: No live CSV reports were generated")
            return 1
        return 0

    return finish


def _report_filters(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> ReportFilters:
    """The --only-* filters; a malformed one is a usage error."""
    sizes = None
    try:
        sizes = parse_only_sizes_filter(args.only_sizes)
    except ValueError as exc:
        parser.error(f"invalid --only-sizes filter: {exc}")
    try:
        threads = validate_integer_filter("--only-threads", args.only_threads)
        nodes = validate_integer_filter("--only-nodes", args.only_nodes)
        iodepths = validate_integer_filter("--only-iodepths", args.only_iodepths)
    except ValueError as exc:
        parser.error(str(exc))
    return ReportFilters(sizes, threads, nodes, iodepths)


def _render_request(
    args: argparse.Namespace,
    filters: ReportFilters,
    groups: Optional[FrozenSet[str]] = None,
) -> RenderRequest:
    return RenderRequest(
        filters,
        LiveReportOptions(
            args.client_shortfall_percent,
            args.client_min_slow_windows,
            args.client_max_timeseries_lines,
            args.client_max_heatmap_rows,
        ),
        bool(args.no_dual_y_axis),
        groups,
        getattr(args, "live_detail", None),
    )


def discover_result_bases(input_dir: str) -> List[str]:
    """Base filenames (without extension) of the benchmark results."""
    bases = set()
    for ext in ("csv", "json", "out"):
        for filepath in glob.glob(os.path.join(input_dir, f"*.{ext}")):
            name = re.sub(RESULT_EXT_RE, "", os.path.basename(filepath))
            if parse_benchmark_filename(name):
                bases.add(re.sub(RESULT_EXT_RE, "", filepath))
    eprint(f"Found {len(bases)} unique benchmark file pairs in {input_dir}")
    return sorted(bases)


def main() -> None:
    """Script entry point."""
    with report_pool() as pool:
        status = start_report(sys.argv[1:], pool)()()
    if status:
        sys.exit(status)


Stage = Callable[[], Callable[[], int]]


def start_report(argv: List[str], pool: Executor) -> Stage:
    """Parse arguments and submit one report's parse work.

    Calling the result waits for that work, writes the results document and
    submits the plots and live reports; calling what it returns waits for
    those, prints the tables, and returns the exit status. A batch starts
    every group, then submits every group's rendering, then finishes each in
    order, keeping the pool full across groups.
    """
    parser = extract_elbencho_parser()
    args = parser.parse_args(argv)
    try:
        validate_analysis_arguments(args)
        if args.from_json:
            return _start_from_json(parser, args, pool)
        args = resolve_report_options(args, "io")
        route_batch_report(args, "io", argv)
        validate_report_inputs(args.input_dirs, args.output_dir)
        comparisons = results_json.load_comparisons(args.comparisons)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not args.input_dirs and not args.test_parse:
        parser.error(
            "at least one input directory is required unless using --test-parse"
        )
    if args.results_fragment and len(unique_inputs(args.input_dirs)) != 1:
        parser.error("--results-fragment requires exactly one input directory")
    if args.test_parse:
        test_parse(args.test_parse)
        return lambda: lambda: 0
    return _start_raw_report(parser, args, pool, comparisons)


def _io_selection(
    args: argparse.Namespace,
    filters: ReportFilters,
    groups: Optional[FrozenSet[str]] = None,
) -> results_json.ReportSelection:
    """What report.html shows: the IO executions the text tables show."""

    def frozen(values: Optional[Set[Any]]) -> Optional[FrozenSet[Any]]:
        return frozenset(values) if values else None

    return results_json.ReportSelection(
        kinds=frozenset(["io"]),
        groups=groups,
        nodes=frozen(filters.nodes),
        threads=frozen(filters.threads),
        sizes=frozen(filters.sizes),
        iodepths=frozen(filters.iodepths),
        live_detail=getattr(args, "live_detail", None),
    )


def _io_inputs(
    args: argparse.Namespace,
    environments: Dict[str, dict],
    filters: ReportFilters,
    output_dir: str,
) -> List[IoResultsInput]:
    """One parse input per input directory, in order."""
    several = len(environments) > 1
    return [
        IoResultsInput(
            input_dir,
            env,
            filters,
            _live_request(args, env, output_dir, f"{number:04d}." if several else ""),
            discover_result_bases(input_dir),
        )
        for number, (input_dir, env) in enumerate(environments.items(), 1)
    ]


def _start_raw_report(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    pool: Executor,
    comparisons: Optional[List[dict]],
) -> Stage:
    """Submit the parse work of raw input directories (see start_report)."""
    # Refuse results from different storage targets before parsing or writing.
    environments = _load_input_environments(unique_inputs(args.input_dirs))
    target_label = guarded_report_target(
        _target_sources(environments),
        args.allow_mixed_targets,
    )
    filters = _report_filters(parser, args)
    output_dir = _report_output_dir(args)
    data = _io_inputs(args, environments, filters, output_dir)
    request = _render_request(args, filters)
    finish_results = _start_io_results(
        args, data, pool, IoPublish(comparisons, _io_selection(args, filters))
    )

    def render() -> Callable[[], int]:
        try:
            document, status = finish_results()
        except ValueError as error:  # a comparison naming unknown sections
            parser.error(str(error))
        sidecars = Path(data[0].live.sidecar_dir or output_dir)
        loaded = document_from_data(document, sidecars.parent)
        # The document is new, so a report.txt from an earlier run must go
        # even when nothing matches now (a batch tracks its own).
        if not args.results_fragment:
            remove_stale_report(output_dir)
        finish = start_document_render(loaded, output_dir, request, target_label, pool)
        if finish is None:
            if args.results_fragment:
                # The batch reports a group whose filters matched nothing.
                return lambda: 0
            if args.batch_group:
                # Beside other documents, matching nothing is not an error.
                return lambda: status
            eprint(f"{NO_TEXT_REPORT}; results.json was written")
            return lambda: status or 1
        return lambda: finish() or status

    return render


def _publish_from_json_html(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    documents: List[LoadedDocument],
    comparisons: Optional[List[dict]],
    selection: results_json.ReportSelection,
) -> None:
    try:
        results_json.publish_report_html(
            documents, args.output_dir, comparisons, selection
        )
    except ValueError as error:  # a comparison naming unknown sections
        parser.error(str(error))


def _start_document_renders(
    output_dir: str,
    documents: List[LoadedDocument],
    labels: List[str],
    requests: List[RenderRequest],
    pool: Executor,
) -> List[Callable[[], int]]:
    """Start each document's rendering; those with nothing to report are left out.

    Arguments and selection are valid by now, so each document's previous
    report.txt can go: a render that finds nothing must not leave it behind.
    """
    finishes = []
    for number, (loaded, label, request) in enumerate(
        zip(documents, labels, requests), 1
    ):
        document_dir = document_output_dir(output_dir, number, len(documents))
        remove_stale_report(document_dir)
        finishes.append(
            start_document_render(loaded, document_dir, request, label, pool)
        )
    return [finish for finish in finishes if finish is not None]


def _start_from_json(
    parser: argparse.ArgumentParser, args: argparse.Namespace, pool: Executor
) -> Stage:
    """Render text, PNGs and report.html from results documents.

    Several documents render into per-document subdirectories
    (``document_output_dir``) and share one report.html. A batch document
    renders like a batch report (group reports and reports.txt).
    """
    documents, comparisons, groups = results_json.load_from_json_inputs(parser, args)
    batches = [loaded for loaded in documents if is_batch_document(loaded.data)]
    if batches and not args.batch_group:
        raise SystemExit(report_documents(documents, args, "io"))
    filters = _report_filters(parser, args)
    # Options not given are each document's recorded ones.
    requests = [
        _render_request(
            resolve_report_options(args, "io", recorded_options(loaded.data)),
            filters,
            groups,
        )
        for loaded in documents
    ]
    labels = [
        guarded_document_target(
            _render_groups(loaded.data, request), args.allow_mixed_targets
        )
        for loaded, request in zip(documents, requests)
    ]
    incomplete = not all(
        results_json.document_is_complete(loaded.data) for loaded in documents
    )

    def render() -> Callable[[], int]:
        status = EXIT_INCOMPLETE if args.require_complete and incomplete else 0
        if not args.batch_group:
            _publish_from_json_html(
                parser,
                args,
                documents,
                comparisons,
                _io_selection(args, filters, groups),
            )
        finishes = _start_document_renders(
            args.output_dir, documents, labels, requests, pool
        )
        if not finishes:
            empty = _no_text_status(args, status)
            return lambda: empty
        return lambda: next((r for r in [f() for f in finishes] if r), 0) or status

    return render


def _no_text_status(args: argparse.Namespace, status: int) -> int:
    """The exit status with nothing to report: in a batch group, filters
    matching nothing is not an error; elsewhere it is 1 (or 3)."""
    if args.batch_group:
        return status
    eprint(NO_TEXT_REPORT)
    return status or 1


if __name__ == "__main__":
    # Run as the importable reporter module so pool workers can load its tasks.
    load_engine().main()
