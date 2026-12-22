<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# Changelog

Notable changes in each release. Versions follow [Semantic Versioning](https://semver.org/);
see [docs/VERSIONING.md](docs/VERSIONING.md). Each release's notes are its
section below.

## Unreleased

### Breaking

- elbencho 3.4-1 or newer is required (default image and downloads:
  v3.4-1). `validate_env.sh` and every launcher that runs elbencho check
  it. Fetching or building a tarball replaces older downloads; if that
  download fails, the tarball can still include an old binary whose version
  the build host cannot verify (it warns).
- Netbench (beta) nodes must share an IP subnet, and firewalls must allow
  peer TCP on OS-chosen ports, not `NETBENCH_PORT` plus 1000: elbencho 3.4
  changed both. See
  [Network requirements](docs/NETWORK_TESTING.md#network-requirements).
- Filesystem reports drop `--markdown`; open `report.html` instead. Netbench
  and Warp keep `--markdown`.
- Several input directories need an `--output-dir` that is not one of them.

See [Upgrading from v2.1.0](docs/FILESYSTEM_TESTING.md#upgrading-from-v210).

### Added

- `KUBECTL_NODE_SELECTOR` accepts `|`-separated parts whose nodes are
  unioned, for example `nodeGroup=cpu|nodeGroup=gpu`; commas still AND labels
  within a part. `validate_env.sh` warns about a part that matches no Ready
  node and prints every part's count with `--verbose`; a selector must be a
  single line. An attempt or batch created with a union selector cannot be
  resumed by an older version, which rejects the selector at render time
  before creating anything. Worker Pods get no tolerations, so a tainted
  selected node leaves them Pending.

- Every filesystem report writes `report.html`: one file with charts, sortable
  tables, per-run live detail, and comparisons of sections that differ in one
  setting. Charts load Chart.js from a pinned CDN URL; tables work offline.
  See [docs/HTML_REPORT.md](docs/HTML_REPORT.md).
- `--from-json PATH...` renders reports again from one or more `results.json`
  documents, without the raw results; `--comparisons FILE` chooses which
  sections are compared.
- `extract-filesystem.py` is the one filesystem reporting command. It accepts
  several result directories (IO, metadata, or both) and reports them
  together in `--output-dir`. `extract-elbencho.py` and
  `extract-mdtest-elbencho.py` are now its internal engines.
- `results.json` schema 1.1 adds what the text reports read: every live
  domain, producer versions, mdtest commands, and settings text.
- Reports show elbencho 3.4 detail: each client's IOPS and IO latency, the
  slowest single IO, and each service's final latency and completion time.
  `report.html` charts them. Older results report as before.

### Changed

- elbencho results are saved as `.json` instead of `.csv`; `.csv` results
  still report.
- `results.json` schema 2.0 adds the per-client and per-service data above.
  For elbencho 3.4 runs, live `latency.max_us` is the slowest single IO, not
  the slowest interval average. `--from-json` reads schema 1.x and 2.x.
- Filesystem reports always write `results.json`, `report.html`,
  `report.txt`, and PNGs, so `--to-json` is removed; `--live-detail`
  defaults to `full`.
- A batch's `reports/report.html` replaces `reports/index.md`.

### Fixed

- Netbench (beta) works with elbencho 3.4, and exits nonzero when any run
  fails (it exited 0).
- Live steady-window latency leaves out the sample at the window's start,
  as throughput does, so a warm-up spike no longer sets its maximum.
- A Slurm site message on `sbatch`'s stderr no longer corrupts the job ID,
  which made launchers abandon a running coordinator.
- Reports no longer crash (`BrokenProcessPool`) on hosts with a low
  per-user process limit: numpy no longer starts a thread per CPU in every
  report process.
- Results saved before prepared batches report correctly (an empty
  `executions/` directory, an older `env_used.yaml`).
- Metadata reports reject a malformed `--only-nodes` or `--only-threads`
  (exit 2) instead of warning and reporting unfiltered.
- Python tools rebuild a repository `.venv` built on another OS (e.g. a
  checkout shared by a container and its host) instead of hanging.
- Names with numbers sort by value (`node9` before `node10`, `c_500` before
  `c_1000`): Slurm idle-node CSVs, Warp client legends and window sizes, and
  IO live-fairness lines.
- IO reports leave out elbencho's directory phases (`MKDIRS`, `RMDIRS`,
  `RMFILES`, `STAT`), which live CSVs record alongside write and read.

## [2.1.0] - 2026-10-29

### Added

- `--to-json` writes a versioned, schema-validated results document for a
  filesystem batch or result directory, with optional live-client detail. See
  [docs/MACHINE_READABLE_RESULTS.md](docs/MACHINE_READABLE_RESULTS.md).
- Live CSV reports add a fairness plot, a fleet latency panel, and "Live
  fairness" lines in `report.txt`; `results.json` adds `steady`, `fairness`,
  and `latency`. See
  [docs/FILESYSTEM_TESTING.md](docs/FILESYSTEM_TESTING.md#live-client-and-latency-reports).
- `utils/build/fetch_elbencho.sh` downloads the pinned elbencho binaries
  without building a deployment archive.

### Changed

- Live fairness is a table under each results table, in the same row order;
  `--markdown` keeps one line per phase.
- Reports are faster: live CSV analysis and plots run in parallel.
- Report PNGs are about 15% larger, for about 10% faster reports.
- The report caches are removed: `--to-csv`/`--from-csv` (filesystem and
  netbench) and `--to-json`/`--from-json` (Warp). Reports read raw results.
- Live-client analysis compares clients with the fleet median over a steady
  window instead of z-scores. `--client-shortfall-percent` and
  `--client-min-slow-windows` replace `--client-outlier-threshold` and
  `--client-min-underperform-segments`; the heatmap is now
  `client-ratio-heatmap.png`, and the client summary and `results.json`
  z-score fields are replaced.
- Filesystem reports drop `--per-client-plots`: per-client live outputs are
  always written when live CSVs are present.
- IO sweeps capture live CSVs by default. An `env.sh` copied from an older
  template still sets `ELBENCHO_LIVE_CSV_EXTENDED=0`; delete that line.
- `MODULES` is removed from `env.sh`.
- `SLURM_JOB_POLL_INTERVAL_SECONDS` defaults to 60 (was 15), to poll shared
  Slurm clusters less often. An `env.sh` copied from an older template still
  sets 15.
- Kubernetes `--collect` gzips the results transfer and checks its size and
  SHA-256 against the Pod's, retrying a transfer cut short in transit.
- A failed Kubernetes operation writes one diagnostics folder, with a
  `SUMMARY.txt` stating the cause and fix, and `--collect` records every
  transfer try in the attempt's `transfer.tsv`.

## [2.0.0] - 2026-10-19

### Breaking

- On Kubernetes, every `TEST_DIRS` key and `--read-from` path names its claim:
  `[namespace/]claim:path`. `KUBECTL_PVC` and `KUBECTL_PV` are removed.
- `--env-override` may no longer set `TEST_DIRS` or `FS_MAX_*`; put them in a
  `--target` file.
- One filesystem report no longer combines results from different storage
  targets, such as sweep directories with different `TEST_DIRS` passed
  together; `--allow-mixed-targets` combines them anyway. Batch reports are
  unaffected: each group is reported separately.

See [Upgrading from v1.8.0](docs/FILESYSTEM_TESTING.md#upgrading-from-v180).

### Added

- Spread load across several filesystems with weighted `TEST_DIRS` roots, now
  also across Kubernetes claims
  ([#16](https://github.com/NVIDIA/storage-scale-test/issues/16)). See
  [Testing several filesystems](docs/FILESYSTEM_TESTING.md#testing-several-filesystems).
- Compare filesystems in one batch with one `--target` file each, then report
  the batch directory as usual: each target gets its own report. A Kubernetes
  batch can span namespaces. See
  [Storage target reference](docs/FILESYSTEM_TESTING.md#storage-target-reference)
  and [Several Kubernetes namespaces](docs/FILESYSTEM_TESTING.md#several-kubernetes-namespaces).
- `STORAGE_TARGET_NAME` names a storage target (derived from `TEST_DIRS` when
  unset); results and reports record it. See
  [Reporting per target](docs/FILESYSTEM_TESTING.md#reporting-per-target).
- Repeat `--env-override` to stack workload files. See
  [Workload override files](docs/FILESYSTEM_TESTING.md#workload-override-files).
- After a failure, `--status` (and `--collect` on Kubernetes) names the failed
  cell and its group, plus `FAILED_LOG`: the console output holding the
  benchmark's error. Kubernetes now saves the failed coordinator's log (up to
  its last 16 MiB), not just its last 200 lines. See
  [Resume after failure](docs/FILESYSTEM_TESTING.md#resume-after-failure).

### Changed

- Buffered random writes now visit every block of each file once, in random
  order, so files reach full size. They used unaligned offsets that could
  repeat and leave files short, failing a later random read; buffered
  random-write results differ from v1.8.0.
- `validate_env.sh` is faster, especially on busy Slurm clusters, and prints a
  short summary unless `--verbose`. Errors name the node and the likely cause
  (such as a filesystem that cannot mount or is not writable).
- `KUBECTL_ELBENCHO_IMAGE` defaults to the pinned elbencho image when unset.
- CSV exports gain a `storage_target_name` column; older CSVs still load.

## [1.8.0] - 2026-10-09

### Added

- Kubernetes (`EXECUTION_SUBSTRATE=kubectl`) runs filesystem IO and
  metadata sweeps alongside SSH and Slurm. Sweeps run in the cluster; use
  `--status`, `--collect`, `--cancel`, and `--resume` to follow them. See
  [Kubernetes](README.md#kubernetes).
- Prepared filesystem batches: build a set of IO and metadata sweeps with
  `--batch` and `--append`, run them together with `--start`, and report
  them with `utils/extract-filesystem.py`, which also saves one combined
  `reports.txt`. See
  [Prepared filesystem batches](docs/FILESYSTEM_TESTING.md#prepared-filesystem-batches).
- Workload override files: `--env-override FILE` changes selected workload
  settings for one run or batch group without editing `env.sh`. See
  [Workload override files](docs/FILESYSTEM_TESTING.md#workload-override-files).
- Metadata sweeps can be resumed with `--resume`, like IO sweeps. See
  [Metadata sweeps](docs/FILESYSTEM_TESTING.md#metadata-sweeps).
- Completion-based IO sweeps: buffered IO, multiple `TEST_DIRS` roots, or
  `--run-to-completion` process a finite dataset once instead of running
  for a fixed time. See [First IO sweep](docs/FILESYSTEM_TESTING.md#first-io-sweep).
- Project versions: commands accept `--version`, results record the
  version that produced them, and reports list it. See
  [docs/VERSIONING.md](docs/VERSIONING.md).
- Deployment tarballs and release source archives carry their version
  and detect later edits.

### Changed

- Result tools are executable Python (`utils/extract-*.py`,
  `utils/summarize-elbencho.py`) that set up `.venv` on first use; the
  `.sh` wrappers are gone, so update scripts that call them.
- elbencho v3.2-1 is the pinned download and default Kubernetes image.
- Deployment tarballs leave out object storage credentials. See
  [Prepare the tools](docs/OBJECT_STORAGE_TESTING.md#prepare-the-tools).
