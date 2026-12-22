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

# HTML report

Every filesystem report writes `report.html`: one file for a single run, a
sweep, a batch, or several inputs. It is rendered from
[`results.json`](MACHINE_READABLE_RESULTS.md); see
[filesystem reporting](FILESYSTEM_TESTING.md#filesystem-reporting) for how to
produce it. Open it in a browser.

- Tables are plain HTML and work offline.
- Charts use Chart.js, loaded from a pinned CDN URL with an integrity hash.
  Offline, chart boxes say so.
- Charts draw when scrolled into view or when a run is expanded. Heatmaps
  show the 64 worst clients and client tables the 200 slowest.
- Light and dark mode follow the browser; the Light/dark button switches.
  Tables sort by column; "Show all columns" reveals the rest. The contents
  sidebar has a filter.

## Page structure

1. Summary: sources (collapsed), headline cards, and the TL;DR table (best
   result per section).
2. Comparisons, when sections pair (see
   [comparisons](FILESYSTEM_TESTING.md#comparisons)).
3. One section per group, IO shape (block sizes, access, IO mode) and
   phase, write before read: the settings that apply to its runs, sweep
   charts, the results table, and the live fairness table (collapsed);
   metadata sections show rates and latency. The title
   also names a node count all runs share ("single node"; the tables then
   omit the nodes column) and phases of 10 minutes or more ("30 min per
   phase").
4. Per-run detail inside each section, collapsed on load: live charts, and
   the per-service charts, which need only `results.json` and so appear
   without live data too. elbencho's `SYNC` and `DROPCACHE` phases move no
   data and are left out (`results.json` keeps them).
5. Provenance, per document: command, versions (including elbencho's), source
   paths and hashes, and diagnostics (collapsed).

Columns that need elbencho 3.4 results are left out when no row has a value,
so older results render as before.

## Referring to a part

- **Figure N.M, Table N.M:** N is the chapter (1 Summary, then Comparisons
  if present, then one per section, last Provenance); M counts within it.
  Numbers shift between reports.
- **Hover `#`:** each heading, figure and table shows a permalink with its
  template name. The anchor is derived from content, so it is stable:
  `g<group>-<shape>[-<phase>]-<template>`, for example
  `g0003-1m-seq-dio-write-sweep-throughput`; `-<phase>` is left out when
  the shape has only one phase.
  - Per-run detail adds `-r<execution>-<phase>` after the template, for
    example `g0003-1m-seq-dio-write-run-heatmap-r0001-write`.
  - Templates split per phase or operation end in `-write`, `-read`,
    `-create`, and so on.
  - A chart of more than 20 configurations splits into balanced parts, each
    ending in `-part<N>` after any other tail (`...-latency-write-part2`).
  - With several documents, anchors start with `d<N>-`.
  - Comparisons use `cmp-<setting>-<hash>-<suffix>`.
- Feedback that names a template ("make `run-heatmap` taller") applies to
  every instance; a figure number or an anchor names one.

## Templates

| Template | Content |
| --- | --- |
| `header-cards` | Summary cards: peak read/write GB/s and IOPS, peak create/stat/delete ops/s. Millions show as `109M`; hover for the exact value. |
| `tldr-table` | Best result per section: test, target, IO size, threads, depth, nodes, performance, p99. |
| `comparison-chart` | Overlay of paired sections: throughput, per-node share and p99 vs the swept dimension (bars for one point), plus aggregate time series. |
| `sweep-throughput` | Aggregate GB/s vs the swept dimension; full width unless the IO size is 64 KiB or less. |
| `sweep-iops` | Aggregate IOPS: full width and linear for IO sizes of 64 KiB or less, else log scale. |
| `sweep-efficiency` | Scaling efficiency vs nodes (node sweeps). |
| `sweep-share` | GB/s per node vs nodes (node sweeps). |
| `sweep-latency` | p50 and p99 latency, log scale; one chart per phase (`-write`, `-read`). |
| `sweep-histogram` | Latency histogram at peak throughput. |
| `results-table` | One row per execution: a table per phase, write then read (IO; `-write`, `-read`), or per operation (metadata; `-create`, `-stat`, `-delete`). The `run` ID column is behind "Show all columns" and links to the run's detail. With `--svcstats` minmax results (elbencho 3.4), the slowest and fastest host's MB/s and ops/s and their ratio are added, with or without live data. |
| `fairness-table` | Live fairness in the steady window, collapsed on load: a table per phase (`-write`, `-read`), one row per execution; `none (reason)` when the window was rejected (e.g. phase too short). `lat max ms` (the largest single IO) is shown only for elbencho 3.4 runs; `lat max ÷ p50` uses the per-IO max for 3.4 and the largest interval mean before. elbencho 3.4 adds the worst client's mean latency over the median and the client with the highest final p99 with its ratio to the phase p99. |
| `md-rates` | Metadata ops/s vs the swept dimension; one chart per operation when several configurations are swept. |
| `md-latency` | Metadata p50 and p99 latency; split per operation like `md-rates`. |
| `run-aggregate` | One run's aggregate throughput and latency over time; with elbencho 3.4, a dashed line for the slowest single IO per interval. |
| `run-spread` | Per-client p10-p90 band and median over time. |
| `run-fairness` | Jain index over time. |
| `run-clients` | The slowest clients, median and fastest client over time. |
| `run-heatmap` | Clients by interval, slowest first, each as a share of the fleet median. |
| `run-client-table` | Per-client summary, slowest first; with elbencho 3.4, steady ops/s and IO latency, and the client's final latency percentiles and completion time from `--svcstats`. |
| `run-client-scatter` | Per client, steady MB/s against steady mean IO latency, coloured by class (`ok` is normal); hover names the client. Low throughput at normal latency points at the client host, high latency at its IO path. Needs elbencho 3.4 and two or more clients; at most 500 points. |
| `service-latency` | Per IO phase with two or more services (elbencho 3.4 `--svcstats`): each service's final p99 and p50, ordered by p99, with the phase p99 dashed. Hover names the host; at most 300 services are drawn. |
| `service-completion` | The same services' completion times, shortest first. |
| `provenance` | Command, versions, sources, diagnostics. |

The swept dimension goes on x (nodes, then threads, then IO depth), with one
series per remaining combination. Per-client templates (`run-clients`,
`run-heatmap`, `run-client-table`) need
[`--live-detail full`](FILESYSTEM_TESTING.md#live-detail-levels).
The template names are `TEMPLATES` in `lib/report_html/model.py`.
