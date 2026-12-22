#!/usr/bin/env bash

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

if (( BASH_VERSINFO[0] < 4 \
        || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 4) )); then
    printf 'Bash 4.4 or newer is required; on macOS run: brew install bash\n' >&2
    exit 1
fi

# Boilerplate to find the deployment before parsing the operation. Environment
# loading is intentionally deferred until argument grammar is known.
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" &>/dev/null && pwd) || {
    echo "Error: Failed to determine script directory" >&2
    exit 1
}
if [[ ! -d "${SCRIPT_DIR}" ]]; then
    echo "Error: Script directory '${SCRIPT_DIR}' does not exist" >&2
    exit 1
fi
readonly SCRIPT_DIR
# shellcheck source=lib/project_version.sh
# shellcheck disable=SC1091
source "$SCRIPT_DIR/../../lib/project_version.sh" || exit 1
project_version_option "$SCRIPT_DIR/../.." "$@"
project_version_export "$SCRIPT_DIR/../.."
readonly INVOKING_EXECUTION_SUBSTRATE="${EXECUTION_SUBSTRATE:-}"
# The original arguments, quoted into the batch commands suggested when a
# plain run is given more than one --target.
readonly -a LAUNCHER_ARGUMENTS=("$@")

# Prepared batches are routed before env.sh can redefine a saved workload.
if [[ -f "$SCRIPT_DIR/../../lib/_batch_functions.sh" ]]; then
    # The independent batch library restores globals only in isolated contexts.
    # shellcheck source=/dev/null
    source "$SCRIPT_DIR/../../lib/_batch_functions.sh" || exit 1
    batch_route_rc=0
    elbencho_batch_cli_route io "$0" "$@" || batch_route_rc=$?
    [[ "$batch_route_rc" == 2 ]] || exit "$batch_route_rc"
fi

print_usage() {
    cat << EOF
Usage: $0 [FLAGS] --nodes <node_spec>
   or: $0 [FLAGS] --delete-only <path>
   or: $0 --resume <results_dir>
   or: $0 --status <results_dir>
   or: $0 --cancel <results_dir>
   or: $0 --collect <results_dir>
   or: $0 --batch [FLAGS] [--target <file>]... --nodes <node_spec>
   or: $0 --append <batch_dir> [FLAGS] [--target <file>]... --nodes <node_spec>
   or: $0 --start <batch_dir>

Prepared batches: --batch saves the first group without dispatching;
--append adds a group only before first start. Either filesystem launcher can
--start or --resume the mixed batch. Start permanently freezes its execution
set; saved group settings, not today's env.sh, control execution and retries.
--status reports scoped execution progress, collection readiness, and next action.

Runs elbencho on one or more nodes (sweep over node counts and IO sizes), or deletes
a prior sweep subtree with --delete-only, or resumes an interrupted sweep with --resume.

Sweep modes (--write-only, --write-no-read, default, or --read-from <path>):
  --nodes <node_spec>   Required. Comma-separated list of node counts or ranges.

  Node specification format:
    X           Single value (e.g., "5" runs with 5 nodes)
    X-Y         Range from X to Y with increment 1 (e.g., "2-5" runs 2,3,4,5)
    X-Y+Z       Range from X to Y with increment Z (e.g., "1-10+3" runs 1,4,7,10)

  Multiple elements can be comma-separated:
    "1,4,8"         runs with node counts: 1, 4, 8
    "1-4,16"        runs with node counts: 1, 2, 3, 4, 16
    "16,8,4,2,1"    runs with node counts: 16, 8, 4, 2, 1 (descending)
    "3-10+2,13"     runs with node counts: 3, 5, 7, 9, 10, 13

Delete-only (no sweep, no sbatch elbencho workers):
  --delete-only <path>  Remove a strict subdirectory under TEST_DIRS (not the test root).
                        TEST_DIRS comes from env.sh or one --target <file>.
                        Requires EXECUTION_SUBSTRATE=ssh or slurm: runs over SSH on one host
                        or via sbatch on one compute node. --nodes is not used (ignored if set).

Resume (continue an interrupted prior sweep run):
  --resume <results_dir>  Path to a prior \${RESULTS_DIR}/elbencho-<DS>/ directory. Sources
                          the dir's env_used.sh sidecar to restore TEST_DIRS, FS_MAX_*, the
                          ELBENCHO_* settings and the original CLI flags; skips reification;
                          dispatches any executions whose status is not SUCCESS in NNNN order.
                          A node that went bad after the original run is NOT rebound to remaining
                          executions: SLURM srun-steps pick fresh subsets of the live allocation;
                          SSH dispatch calls choose_N_ssh_hosts per execution. Mutually exclusive
                          with all other flags. On Kubernetes, --collect the terminal attempt first.

Kubernetes lifecycle (kubectl sweeps; --status also reports a batch on any substrate):
  --status <results_dir>   Inspect an asynchronous sweep and perform bounded,
                          exact-identity reconciliation when recovery is required.
  --cancel <results_dir>   Stop the exact saved attempt and preserve results.
  --collect <results_dir>  Publish a terminal attempt into the local result tree.

Path modes (at most one; --write-only and --read-from require a single TEST_DIRS entry):
  --write-only          Only mkdir + write; retain one uniquely suffixed data directory per
                        (nodes, IO size, threads, IO depth) execution and print one
                        ELBENCHO_WRITE_ONLY_DATA_DIR=... line for each successful execution.
                        Configure one value in each sweep dimension to create one dataset.
  --write-no-read       Mkdir + write each sweep iteration; skip read; delete test data after each iteration.
                        Shared-directory mode uses a verified, timed distributed RMFILES phase.
  --read-from <path>    Read-only from an existing path under TEST_DIRS. With ELBENCHO_SINGLE_BIG_FILE=0
                        (default), <path> is a directory (treescan). With ELBENCHO_SINGLE_BIG_FILE=1,
                        <path> must be a file passed through to elbencho read (error if <path> is a directory here).
                        On Kubernetes, <path> is [namespace/]claim:path or the Pod path
                        (/mnt/storage-scale-test/<claim>/<path>) that --write-only prints.

Flags:
  -h, --help          Show this help message and exit
  --version           Print the project version and exit
  What to test comes from env.sh or --target; how to test comes from env.sh or --env-override.
  --target <file>     Test the filesystem(s) <file> describes. A target file sets
                      only target settings (TEST_DIRS, which it must set,
                      STORAGE_TARGET_NAME and FS_MAX_*); its TEST_DIRS replaces
                      env.sh's whole, and an FS_MAX_* it omits keeps env.sh's value.
                      Repeat it with --batch/--append: each --target becomes one
                      group, in command-line order, and every --env-override applies
                      to every group. A plain run takes one --target. Accepted only
                      when submitting, with --batch/--append, or (one file) with
                      --delete-only. Saved in env_used.sh.
  --env-override <file>
                      Source <file> after env.sh (and after --target) so its
                      workload settings (MDTEST_*, the ELBENCHO_* sweep lists and
                      file controls) take precedence. It may not set target
                      settings; pass such a file with --target instead. May be
                      repeated: files apply in command-line
                      order, each on top of the previous result (so a later
                      LIST+=(x) extends an earlier list), and the same file
                      twice is an error. Accepted only when submitting or with
                      --batch/--append. Values and the file list are saved in
                      env_used.sh at submission; later lifecycle operations
                      never reread the files or env.sh.
  -b, --bio           Use bio instead of the default dio (direct IO)
  -r, --rand          Use random IO patterns (default: sequential IO; not with ELBENCHO_SINGLE_BIG_FILE=1)
  --run-to-completion Complete each requested write/read phase without
                      benchmark time limits or repetition; size the dataset
                      with ELBENCHO_FILES_PER_NODE and ELBENCHO_FILE_SIZE.
                      Buffered IO and multiple TEST_DIRS roots imply this mode.
                      Otherwise, one-root direct IO is time-limited.

Examples:
  $0 --nodes 1,2,4,6,8
  $0 --nodes 1,4,8,16
  $0 -b -r --nodes 2-4
  $0 --write-only --nodes 4
  $0 --write-no-read --nodes 4
  $0 --read-from /mnt/fs/elbencho-sweep-foo --nodes 8
  $0 --read-from /mnt/fs/elbencho-sweep-foo/elbencho-bigfile --nodes 8
  $0 --delete-only /mnt/fs/elbencho-sweep-foo
  $0 --append <batch_dir> --env-override overrides/large-seq.env --nodes 1,8
  $0 --batch --target targets/vendor-a.env --target targets/vendor-b.env --env-override recipes/large-seq.env --nodes 1,8

EOF
}

# Help wins over any operation, including the --batch forms routed above.
for argument in "$@"; do
    [[ "$argument" != -h && "$argument" != --help ]] || { print_usage; exit 0; }
done

# Initialize flags (if any)
g_bio_or_dio="dio"
rand_option="0"
run_to_completion_option="0"
nodes_spec=""
sweep_write_only="0"
sweep_write_no_read="0"
sweep_read_from=""
delete_only_path=""
resume_dir=""
status_dir=""
cancel_dir=""
collect_dir=""
env_override_files=()
# shellcheck disable=SC2034  # Filled by resolve_env_override_chain, read by name.
env_override_labels=()
target_files=()

# Parse flags
while [[ $# -gt 0 ]]; do
    case $1 in
        -h|--help)
            print_usage
            exit 0
            ;;
        -b|--bio)
            [[ "$g_bio_or_dio" == dio ]] || {
                echo "Error: --bio may be specified only once" >&2
                exit 1
            }
            g_bio_or_dio="bio"
            shift
            ;;
        -r|--rand)
            [[ "$rand_option" == 0 ]] || {
                echo "Error: --rand may be specified only once" >&2
                exit 1
            }
            rand_option="1"
            shift
            ;;
        --run-to-completion)
            [[ "$run_to_completion_option" == 0 ]] || {
                echo "Error: --run-to-completion may be specified only once" >&2
                exit 1
            }
            run_to_completion_option="1"
            shift
            ;;
        --nodes)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --nodes requires an argument" >&2
                print_usage
                exit 1
            fi
            [[ -z "$nodes_spec" ]] || {
                echo "Error: --nodes may be specified only once" >&2
                exit 1
            }
            nodes_spec="$2"
            shift 2
            ;;
        --write-only)
            [[ "$sweep_write_only" == 0 ]] || {
                echo "Error: --write-only may be specified only once" >&2
                exit 1
            }
            sweep_write_only="1"
            shift
            ;;
        --write-no-read)
            [[ "$sweep_write_no_read" == 0 ]] || {
                echo "Error: --write-no-read may be specified only once" >&2
                exit 1
            }
            sweep_write_no_read="1"
            shift
            ;;
        --read-from)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --read-from requires a path argument" >&2
                exit 1
            fi
            [[ -z "$sweep_read_from" ]] || {
                echo "Error: --read-from may be specified only once" >&2
                exit 1
            }
            sweep_read_from="$2"
            shift 2
            ;;
        --env-override)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --env-override requires a file argument" >&2
                exit 1
            fi
            env_override_files+=("$2")
            shift 2
            ;;
        --target)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --target requires a file argument" >&2
                exit 1
            fi
            target_files+=("$2")
            shift 2
            ;;
        --delete-only)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --delete-only requires a path argument" >&2
                exit 1
            fi
            [[ -z "$delete_only_path" ]] || {
                echo "Error: --delete-only may be specified only once" >&2
                exit 1
            }
            delete_only_path="$2"
            shift 2
            ;;
        --resume)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --resume requires a path argument" >&2
                exit 1
            fi
            if [[ -n "$resume_dir" ]]; then
                echo "Error: --resume may be specified only once" >&2
                exit 1
            fi
            resume_dir="$2"
            shift 2
            ;;
        --status)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --status requires a results directory" >&2
                exit 1
            fi
            if [[ -n "$status_dir" ]]; then
                echo "Error: --status may be specified only once" >&2
                exit 1
            fi
            status_dir="$2"
            shift 2
            ;;
        --cancel)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --cancel requires a results directory" >&2
                exit 1
            fi
            if [[ -n "$cancel_dir" ]]; then
                echo "Error: --cancel may be specified only once" >&2
                exit 1
            fi
            cancel_dir="$2"
            shift 2
            ;;
        --collect)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --collect requires a results directory" >&2
                exit 1
            fi
            if [[ -n "$collect_dir" ]]; then
                echo "Error: --collect may be specified only once" >&2
                exit 1
            fi
            collect_dir="$2"
            shift 2
            ;;
        -*)
            echo "Error: Unknown option: $1" >&2
            print_usage
            exit 1
            ;;
        *)
            echo "Error: Unexpected positional argument: $1" >&2
            echo "  This script does not accept positional arguments; use --nodes for sweep modes." >&2
            print_usage
            exit 1
            ;;
    esac
done

_has_workload_options() {
    [[ "$g_bio_or_dio" != dio || "$rand_option" != 0 \
        || "$run_to_completion_option" != 0 || -n "$nodes_spec" \
        || "$sweep_write_only" != 0 || "$sweep_write_no_read" != 0 \
        || -n "$sweep_read_from" || -n "$delete_only_path" \
        || "${#env_override_files[@]}" -gt 0 || "${#target_files[@]}" -gt 0 ]]
}

# Validate that --resume is the only flag in play.
_validate_resume_mutual_exclusivity() {
    if _has_workload_options; then
        echo "Error: --resume is mutually exclusive with the other flags" >&2
        echo "  (when resuming, the original sweep's settings are read from <results_dir>/env_used.sh)" >&2
        exit 1
    fi
    return 0
}

_select_operation() {
    local lifecycle_count=0
    if [[ "${#env_override_files[@]}" -gt 0 && ( -n "$resume_dir$status_dir$cancel_dir$collect_dir" \
            || -n "$delete_only_path" ) ]]; then
        echo "Error: --env-override applies only to a new submission or --batch/--append;" \
            "existing results always use their saved env_used.sh" >&2
        return 1
    fi
    if [[ "${#target_files[@]}" -gt 0 && -n "$resume_dir$status_dir$cancel_dir$collect_dir" ]]; then
        echo "Error: --target applies only to a new submission, --delete-only, or" \
            "--batch/--append; existing results always use their saved env_used.sh" >&2
        return 1
    fi
    # --delete-only uses one target file only to locate TEST_DIRS.
    if [[ "${#target_files[@]}" -gt 1 && -n "$delete_only_path" ]]; then
        echo "Error: --delete-only takes at most one --target file" \
            "(${#target_files[@]} given): it resolves one TEST_DIRS root to check the path against" >&2
        return 1
    fi
    [[ -n "$resume_dir" ]] && lifecycle_count=$((lifecycle_count + 1))
    [[ -n "$status_dir" ]] && lifecycle_count=$((lifecycle_count + 1))
    [[ -n "$cancel_dir" ]] && lifecycle_count=$((lifecycle_count + 1))
    [[ -n "$collect_dir" ]] && lifecycle_count=$((lifecycle_count + 1))
    if [[ "$lifecycle_count" -gt 1 ]]; then
        echo "Error: --resume, --status, --cancel, and --collect are mutually exclusive" >&2
        return 1
    fi
    if [[ -n "$resume_dir" ]]; then
        _validate_resume_mutual_exclusivity
        SWEEP_OPERATION=resume
    elif [[ -n "$status_dir" || -n "$cancel_dir" || -n "$collect_dir" ]]; then
        if _has_workload_options; then
            echo "Error: lifecycle operations are mutually exclusive with workload flags" >&2
            return 1
        fi
        if [[ -n "$status_dir" ]]; then
            SWEEP_OPERATION=status
        elif [[ -n "$cancel_dir" ]]; then
            SWEEP_OPERATION=cancel
        else
            SWEEP_OPERATION=collect
        fi
    elif [[ -n "$delete_only_path" ]]; then
        if [[ "$run_to_completion_option" == 1 ]]; then
            echo "Error: --run-to-completion is not applicable to --delete-only" >&2
            return 1
        fi
        SWEEP_OPERATION=delete-only
    else
        SWEEP_OPERATION=submit
    fi
    readonly SWEEP_OPERATION
    # A plain run (also a batch group being prepared) tests exactly one target.
    if [[ "$SWEEP_OPERATION" == submit && "${#target_files[@]}" -gt 1 ]]; then
        elbencho_reject_multi_target_run "${#target_files[@]}" "$0" \
            "${LAUNCHER_ARGUMENTS[@]}"
        return 1
    fi
    return 0
}

_select_operation || exit 1

# The Kubernetes lifecycle is intentionally sourced from the deployment, not
# from env.sh.  Keep it lazy so legacy SSH/Slurm deployment tests need not
# carry Kubernetes-only files.  --status/--cancel/--collect call this before
# consulting env.sh, so a changed current configuration cannot retarget a Job.
_source_kubectl_lifecycle_helpers() {
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/kubectl/_nv-elbencho-kubectl-functions.sh" || {
        echo "Error: Kubernetes lifecycle helpers are missing from this deployment" >&2
        return 1
    }
}

# Inspect and restore the saved configuration before consulting today's
# env.sh. New snapshots carry their substrate. A legacy snapshot may use only
# an explicitly inherited SSH/Slurm selector; sourcing current env.sh to infer
# that choice would let configuration drift change the meaning of --resume.
_resume_prepare_saved_snapshot() {
    local dir="$1"
    if [[ ! -d "$dir" ]]; then
        echo "Error: --resume directory does not exist: $dir" >&2
        exit 1
    fi
    local abs
    abs=$(cd "$dir" && pwd) || exit 1
    if [[ ! -f "$abs/env_used.sh" || -L "$abs/env_used.sh" ]]; then
        echo "Error: $abs/env_used.sh not found or is a symlink" >&2
        exit 1
    fi
    if [[ ! -d "$abs/executions" ]]; then
        echo "Error: $abs/executions/ not found (results dir was not reified by this code revision)" >&2
        exit 1
    fi
    OUTPUT_DIR="$abs"
    DS="${OUTPUT_DIR##*-}"
    ELBENCHO_FILE_LAYOUT=worker-directories
    ELBENCHO_FILES_PER_NODE=
    ELBENCHO_FILE_SIZE=
    # A snapshot from before the storage target name derives it from its own
    # settings; it must not inherit the caller's or env.sh's value.
    STORAGE_TARGET_NAME=
    export ELBENCHO_FILE_LAYOUT ELBENCHO_FILES_PER_NODE ELBENCHO_FILE_SIZE \
        STORAGE_TARGET_NAME
    unset EXECUTION_SUBSTRATE
    # shellcheck disable=SC1091  # Trusted, result-directory-local snapshot.
    source "$OUTPUT_DIR/env_used.sh" || {
        echo "Error: failed to source $OUTPUT_DIR/env_used.sh" >&2
        exit 1
    }
    SAVED_EXECUTION_SUBSTRATE="${EXECUTION_SUBSTRATE:-}"
    if [[ -z "$SAVED_EXECUTION_SUBSTRATE" ]]; then
        case "$INVOKING_EXECUTION_SUBSTRATE" in
            ssh|slurm) SAVED_EXECUTION_SUBSTRATE="$INVOKING_EXECUTION_SUBSTRATE" ;;
            *)
                echo "Error: legacy resume snapshots require inherited EXECUTION_SUBSTRATE=ssh or slurm" >&2
                exit 1
                ;;
        esac
    fi
    case "$SAVED_EXECUTION_SUBSTRATE" in
        ssh|slurm|kubectl) ;;
        *)
            echo "Error: saved EXECUTION_SUBSTRATE is unsupported: $SAVED_EXECUTION_SUBSTRATE" >&2
            exit 1
            ;;
    esac
    if [[ -n "$INVOKING_EXECUTION_SUBSTRATE" \
            && "$INVOKING_EXECUTION_SUBSTRATE" != "$SAVED_EXECUTION_SUBSTRATE" ]]; then
        echo "Error: saved EXECUTION_SUBSTRATE=$SAVED_EXECUTION_SUBSTRATE does not match inherited EXECUTION_SUBSTRATE=$INVOKING_EXECUTION_SUBSTRATE" >&2
        exit 1
    fi
    export SAVED_EXECUTION_SUBSTRATE OUTPUT_DIR DS
}

if [[ "$SWEEP_OPERATION" == resume ]]; then
    _resume_prepare_saved_snapshot "$resume_dir"
    if [[ "$SAVED_EXECUTION_SUBSTRATE" == kubectl ]]; then
        _source_kubectl_lifecycle_helpers || exit 1
        kubectl_resume_collected_sweep "$OUTPUT_DIR" || exit 1
        exit 0
    fi
fi

case "$SWEEP_OPERATION" in
    status|cancel|collect)
        _source_kubectl_lifecycle_helpers || exit 1
        kubectl_lifecycle_operation "$SWEEP_OPERATION" \
            "${status_dir:-${cancel_dir:-$collect_dir}}"
        exit $?
        ;;
esac

if [[ ! -f "${SCRIPT_DIR}/../../env.sh" ]]; then
    echo "Error: env.sh not found; copy env.sh.template to env.sh and edit it" >&2
    exit 1
fi
if ! source_output=$("$BASH" -c "source \"\$1\"" env-loader \
        "${SCRIPT_DIR}/../../env.sh" 2>&1); then
    printf "%s\n\nFailed to source env.sh; fix ^^^^^^^^^^\n" "$source_output"
    exit 1
fi

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../env.sh"
# env.sh normally loads lib/env_functions.sh (via env_base.sh), which defines it.
! declare -F apply_kubectl_defaults >/dev/null || apply_kubectl_defaults

if [[ "$SWEEP_OPERATION" == resume ]]; then
    current_substrate="${EXECUTION_SUBSTRATE:-}"
    if [[ "$current_substrate" != "$SAVED_EXECUTION_SUBSTRATE" ]]; then
        echo "Error: saved EXECUTION_SUBSTRATE=$SAVED_EXECUTION_SUBSTRATE does not match current env.sh EXECUTION_SUBSTRATE=$current_substrate" >&2
        exit 1
    fi
    # Restore workload settings after env.sh supplied current transport
    # configuration. The saved selector remains authoritative.
    ELBENCHO_FILE_LAYOUT=worker-directories
    ELBENCHO_FILES_PER_NODE=
    ELBENCHO_FILE_SIZE=
    # A snapshot from before the storage target name derives it from its own
    # settings; it must not inherit the caller's or env.sh's value.
    STORAGE_TARGET_NAME=
    export ELBENCHO_FILE_LAYOUT ELBENCHO_FILES_PER_NODE ELBENCHO_FILE_SIZE \
        STORAGE_TARGET_NAME
    unset EXECUTION_SUBSTRATE
    # shellcheck disable=SC1091  # Trusted, result-directory-local snapshot.
    source "$OUTPUT_DIR/env_used.sh" || exit 1
    EXECUTION_SUBSTRATE="$SAVED_EXECUTION_SUBSTRATE"
    export EXECUTION_SUBSTRATE
fi

# A new submission layers its --target file and then its --env-override files
# over env.sh at top level, in command-line order (each on top of the previous
# result), before any validation or output, so every check and snapshot sees
# effective values. What to test comes from env.sh or the target file; how to
# test comes from env.sh or the overrides.
if [[ "$SWEEP_OPERATION" == submit \
        || ( "$SWEEP_OPERATION" == delete-only && "${#target_files[@]}" -gt 0 ) ]]; then
    reset_env_override_provenance
    reset_target_file_provenance
    target_file="" target_label=""
    if [[ "${#target_files[@]}" -gt 0 ]]; then
        target_file=$(resolve_target_file "${target_files[0]}") || exit 1
        target_label=$(target_file_provenance_label "$target_file") || exit 1
    fi
    if [[ "${#env_override_files[@]}" -gt 0 ]]; then
        resolve_env_override_chain env_override_files env_override_labels || exit 1
    fi
    if [[ -n "$target_file" || "${#env_override_files[@]}" -gt 0 ]]; then
        # Batch preparation passes staged copies and gets the operator's paths
        # as labels; it reuses the combined declarations rather than the files.
        submission_declarations=$(filesystem_submission_declarations \
            "$target_file" "$target_label" env_override_files env_override_labels) || exit 1
        eval "$submission_declarations"
        if [[ -n "${ELBENCHO_BATCH_PREPARE_DIR:-}" ]]; then
            printf '%s\n' "$submission_declarations" \
                > "$ELBENCHO_BATCH_PREPARE_DIR/.env-override-declarations.sh" || exit 1
        fi
    fi
    # Kubernetes roots name their claim; reject anything else before output.
    if [[ "$SWEEP_OPERATION" == submit && "${EXECUTION_SUBSTRATE:-}" == kubectl ]] \
            && declare -F kubectl_validate_test_dirs >/dev/null; then
        kubectl_validate_test_dirs || {
            [[ -z "$target_label" ]] || echo "Error: invalid target file: $target_label" >&2
            exit 1
        }
    fi
fi

# shellcheck disable=SC1091
source "${SCALE_TEST_BASE}/lib/_elbencho_functions.sh"

# Only run directly, not from within slurm unless SSH_ENABLED is set (slurm
# may be used to get nodes to ssh to).
if [ -n "${SLURM_JOB_ID:-}" ] && [ -z "${SSH_ENABLED:-}" ]; then
    echo "Error: Don't run this with slurm, just run it directly." >&2
    exit 1
fi

# Validate the active configuration after env_used.sh has been restored on resume.
_validate_elbencho_sweep_environment() {
    local test_dirs_declaration
    # shellcheck disable=SC2153  # TEST_DIRS is loaded from env.sh or env_used.sh
    test_dirs_declaration=$(declare -p TEST_DIRS 2>/dev/null || true)
    if [[ -z "$test_dirs_declaration" || ${#TEST_DIRS[@]} -eq 0 ]]; then
        echo "Error: Filesystem testing is not enabled (TEST_DIRS is empty)" >&2
        echo "  Set TEST_DIRS in env.sh or pass --target FILE" >&2
        return 1
    fi
    export FS_ENABLED=1

    local validation_failed=0
    if ! validate_integer_array ELBENCHO_SCALE_THREAD_LIST >&2; then
        validation_failed=1
    fi
    if ! validate_elbencho_io_sizes >&2; then
        validation_failed=1
    fi
    if ! validate_integer_array ELBENCHO_IODEPTH_LIST >&2; then
        validation_failed=1
    fi
    if ! validate_elbencho_file_workload_env >&2; then
        validation_failed=1
    fi
    if ! validate_elbencho_duration >&2; then
        validation_failed=1
    fi
    if ! validate_elbencho_live_csv >&2; then
        validation_failed=1
    fi
    # A resumed snapshot records the effective (possibly derived) name, which
    # was validated when it was submitted.
    if [[ "$SWEEP_OPERATION" == submit ]] && ! validate_storage_target_name; then
        validation_failed=1
    fi

    # Kubernetes runs the pinned image's elbencho; delete-only never runs elbencho.
    if [[ -z "${KUBECTL_ENABLED:-}" && "$SWEEP_OPERATION" != delete-only ]] \
            && ! elbencho_check_binary_version "$ELBENCHO"; then
        validation_failed=1
    fi

    if [[ "$validation_failed" -ne 0 ]]; then
        echo "Error: Elbencho configuration validation failed. Fix the errors above and try again." >&2
        return 1
    fi
    return 0
}

_run_delete_only_path() {
    local path="$1"
    local ds_delete
    ds_delete=$(date -u +"%Y%m%dZ%H%M%S")
    local delete_output_dir="${RESULTS_DIR}/elbencho-${ds_delete}"
    mkdir -p "${delete_output_dir}" || return 1

    if [[ -n "${SSH_ENABLED:-}" ]]; then
        if ! ensure_all_ssh_nodes_can_elbencho; then
            echo "Error: Failed to ensure all ssh nodes can elbencho (needed for delete helper files)" >&2
            return 1
        fi
        local ssh_host=""
        if [[ -n "${SSH_NODELIST:-}" ]]; then
            ssh_host="${SSH_NODELIST%%,*}"
        elif [[ ${#SSH_ALL_HOSTS[@]} -gt 0 ]]; then
            ssh_host="${SSH_ALL_HOSTS[0]}"
        else
            echo "Error: No SSH host available for --delete-only (set SSH_NODELIST or SSH_HOST_LIST)." >&2
            return 1
        fi
        local ssh_log="${delete_output_dir}/elbencho-delete-only-${ds_delete}-ssh.log"
        echo "Delete-only log (SSH): ${ssh_log}" >&2
        local status_dir
        status_dir=$(mktemp -d) || return 1
        run_ssh_single "$ssh_host" "${status_dir}/delete.rc" >(tee -a "$ssh_log") "" \
            "@${SCRIPT_DIR}/ssh/_nv-elbencho-delete-only-scriptlet.sh" "$path"
        local rc
        rc=$(tr -d '\r\n' <"${status_dir}/delete.rc" 2>/dev/null || echo 1)
        rm -rf "${status_dir}"
        [[ "$rc" =~ ^[0-9]+$ ]] || rc=1
        return "$rc"
    fi
    if [[ -n "${SLURM_ENABLED:-}" ]]; then
        local -a sbatch_cmd
        if ! build_sbatch_cmd sbatch_cmd; then
            return 1
        fi
        # shellcheck disable=SC2034  # Used by run_sbatch_job
        local sleep_time=10
        local log_files=()
        # shellcheck disable=SC2034  # Used by run_sbatch_job
        local g_sbatch_opts=()
        # run_sbatch_job assigns JOBID; nameref keeps a conventional local name (Sonar S7684).
        local job_id=""
        # shellcheck disable=SC2034  # JOBID is the nameref alias to job_id, written by run_sbatch_job
        declare -n JOBID=job_id
        local job_name
        job_name=$(make_sbatch_job_name "elbencho-delete" "$ds_delete" "")
        local output_fmt
        output_fmt="${delete_output_dir}/elbencho-delete-only-%j.out"
        cd "${SCRIPT_DIR}" || return 1
        # Consumed indirectly by run_sbatch_job (same shell scope; static analyzers do not always track)
        : "${#sbatch_cmd[@]}" "$sleep_time" "${g_sbatch_opts[*]:-}"
        if ! run_sbatch_job 1 "$job_name" "$output_fmt" "Delete-only" \
            sbatch/_nv-elbencho-delete-only.sh "$path"; then
            return 1
        fi
        tail_until_complete "$job_id" "${log_files[@]}"
        return $?
    fi
    echo "Error: --delete-only supports EXECUTION_SUBSTRATE=ssh or slurm (current: ${EXECUTION_SUBSTRATE:-unset})" >&2
    return 1
}

# --resume short-circuits everything else: rehydrate the prior sweep's
# configuration from <dir>/env_used.sh, then dispatch any non-SUCCESS executions
# already reified under <dir>/executions/ via the SLURM coordinator or SSH loop.
if [[ -n "$resume_dir" ]]; then
    echo "Resuming sweep at $OUTPUT_DIR (DS=$DS)"
    # shellcheck disable=SC2154  # dio_or_bio comes from env_used.sh.
    g_bio_or_dio="$dio_or_bio"
    _validate_elbencho_sweep_environment || exit 1
    validate_elbencho_sweep_workload_mode \
        "$g_bio_or_dio" "$rand_option" "$sweep_read_from" "$run_to_completion_option" || exit 1

    # Per-resume log file (separate from the original run's runner log so we
    # preserve forensics from both attempts in the same dir).
    resume_log="${OUTPUT_DIR}/elbencho-sweep-${DS}-resume-$(date -u +%Y%m%dZ%H%M%S).log"
    echo "Resume log: ${resume_log}"
    exec 1> >(tee -a "${resume_log}")
    exec 2> >(tee -a "${resume_log}" >&2)
    echo "storage-scale-test $STORAGE_SCALE_TEST_VERSION"

    cd "${SCALE_TEST_BASE}/storage-tests/fs" || exit 1
    export DS

    if [[ -n "$SLURM_ENABLED" ]]; then
        dispatch_slurm_executions "$OUTPUT_DIR"
        exit $?
    fi
    if [[ -n "$SSH_ENABLED" ]]; then
        dispatch_ssh_executions "$OUTPUT_DIR"
        exit $?
    fi
    echo "Error: --resume supports EXECUTION_SUBSTRATE=ssh or slurm (current: ${EXECUTION_SUBSTRATE:-unset})" >&2
    exit 1
fi

_validate_elbencho_sweep_environment || exit 1

# Mutual exclusivity of path modes
mode_count=0
[[ "$sweep_write_only" == "1" ]] && mode_count=$((mode_count + 1))
[[ "$sweep_write_no_read" == "1" ]] && mode_count=$((mode_count + 1))
[[ -n "$sweep_read_from" ]] && mode_count=$((mode_count + 1))
[[ -n "$delete_only_path" ]] && mode_count=$((mode_count + 1))
if [[ "$mode_count" -gt 1 ]]; then
    echo "Error: Use at most one of --write-only, --write-no-read, --read-from, and --delete-only." >&2
    exit 1
fi

if [[ -z "$delete_only_path" ]] && ! validate_elbencho_single_big_file_env "$sweep_read_from" >&2; then
    exit 1
fi

if [[ -n "$delete_only_path" ]]; then
    if [[ -z "${SLURM_ENABLED:-}" && -z "${SSH_ENABLED:-}" ]]; then
        echo "Error: --delete-only supports EXECUTION_SUBSTRATE=ssh or slurm (current: ${EXECUTION_SUBSTRATE:-unset})" >&2
        exit 1
    fi
    if ! validate_elbencho_sweep_single_test_dirs_key; then
        exit 1
    fi
    if ! validate_elbencho_sweep_delete_only_path "$delete_only_path"; then
        exit 1
    fi
    if ! _run_delete_only_path "$delete_only_path"; then
        exit 1
    fi
    exit 0
fi

if [[ -z "$nodes_spec" ]]; then
    echo "Error: --nodes is required (unless using --delete-only)." >&2
    print_usage
    exit 1
fi

if [[ "${ELBENCHO_SINGLE_BIG_FILE:-0}" == "1" && "$rand_option" == "1" ]]; then
    echo "Error: ELBENCHO_SINGLE_BIG_FILE=1 is mutually exclusive with -r / --rand (single-big-file mode is sequential IO only)." >&2
    exit 1
fi

# Parse --nodes specification into array
node_counts_output=""
if ! node_counts_output=$(parse_range_specification "$nodes_spec"); then
    echo "Error: Invalid node specification: $nodes_spec" >&2
    exit 1
fi
mapfile -t node_counts <<<"$node_counts_output"
if [[ ${#node_counts[@]} -eq 0 ]]; then
    echo "Error: Node specification produced no node counts" >&2
    exit 1
fi

max_node_count=0
for node_count in "${node_counts[@]}"; do
    if [[ "$node_count" -gt "$max_node_count" ]]; then
        max_node_count="$node_count"
    fi
done

# Complete all CLI/mode-aware validation before selecting DS or creating any
# output. Invalid exact-workload requests must leave no partial result run.
completion_reason=explicit
if [[ "$run_to_completion_option" == 0 ]]; then
    if [[ "$g_bio_or_dio" == bio ]]; then
        completion_reason="buffered IO"
    else
        completion_reason="multiple TEST_DIRS roots"
    fi
fi
run_to_completion_option=$(resolve_elbencho_completion_mode \
    "$g_bio_or_dio" "$run_to_completion_option") || exit 1
if [[ -z "$sweep_read_from" && ( "${ELBENCHO_FILE_LAYOUT:-worker-directories}" == shared-directory \
        || "${ELBENCHO_SINGLE_BIG_FILE:-0}" == 1 ) ]]; then
    echo "Termination: completion (generated shared dataset)"
elif [[ "$run_to_completion_option" == 1 ]]; then
    echo "Termination: completion ($completion_reason); duration sizes automatic datasets, not runtime"
else
    echo "Termination: time-limited (single-root direct IO)"
fi
validate_elbencho_sweep_workload_mode \
    "$g_bio_or_dio" "$rand_option" "$sweep_read_from" "$run_to_completion_option" || exit 1

if [[ "$sweep_write_only" == "1" || -n "$sweep_read_from" ]]; then
    validate_elbencho_sweep_single_test_dirs_key || exit 1
    validate_elbencho_sweep_one_generated_target_dir || exit 1
fi
if [[ -n "$sweep_read_from" ]]; then
    # Kubernetes also accepts the Pod path that --write-only prints.
    if [[ "${EXECUTION_SUBSTRATE:-}" == kubectl ]]; then
        _kubectl_claims_load_helpers \
            && kubectl_read_from_logical_path "$sweep_read_from" sweep_read_from || exit 1
    fi
    validate_elbencho_sweep_read_from_path "$sweep_read_from" || exit 1
    validate_elbencho_single_big_file_read_from_is_not_dir \
        "$sweep_read_from" || exit 1
fi

# Using one datestamp for all the jobs will give output parsing script(s)
# more options for how to group-by when given just a directory containing
# these log files (easier to specify).
DS=${ELBENCHO_BATCH_DATESTAMP:-$(date -u +"%Y%m%dZ%H%M%S")}
OUTPUT_DIR=${ELBENCHO_BATCH_PREPARE_DIR:-"${RESULTS_DIR}/elbencho-${DS}"}

mkdir -p "$OUTPUT_DIR"

write_elbencho_env_used "${OUTPUT_DIR}/env_used.yaml" \
    "$g_bio_or_dio" "$rand_option" "$run_to_completion_option" \
    "$sweep_write_only" "$sweep_write_no_read" "$sweep_read_from" "$nodes_spec"

# Log output to file as well as the invoking stdout/stderr streams
out_log="${OUTPUT_DIR}/elbencho-sweep-${DS}-runner.log"
exec 1> >(tee -a "${out_log}")
exec 2> >(tee -a "${out_log}" >&2)
echo "storage-scale-test $STORAGE_SCALE_TEST_VERSION"

print_target_file_summary
print_env_override_summary
print_storage_target_summary

cd "${SCALE_TEST_BASE}/storage-tests/fs" || exit 1

export DS

if [[ -n "$sweep_read_from" ]]; then
    if [[ -d "$sweep_read_from" ]]; then
        :
    elif [[ "${ELBENCHO_SINGLE_BIG_FILE:-0}" == "1" ]]; then
        echo "Note: --read-from is not a directory on this host (ok for ELBENCHO_SINGLE_BIG_FILE file path or compute-only FS): $sweep_read_from" >&2
    else
        echo "Warning: --read-from path is not a directory on this host (may be visible only on compute nodes): $sweep_read_from" >&2
    fi
    if [[ "${ELBENCHO_SINGLE_BIG_FILE:-0}" != "1" ]]; then
        echo "Cached treefile (unlink to rescan): ${sweep_read_from}/.storage-scale-test-elbencho-treefile.txt"
    fi
fi

if [[ -n "$SLURM_ENABLED" && -z "${ELBENCHO_BATCH_PREPARE_DIR:-}" ]]; then
    print_slurm_node_warnings "$max_node_count"
fi

# Reify every (nodes, io_size, thread_count, io_depth) tuple into a
# self-contained executions/NNNN.sh + NNNN.status=PENDING. This is the
# canonical record of what the run will execute, and is the unit of
# resumability if interrupted.
if ! reify_all_elbencho_executions "$OUTPUT_DIR" "$nodes_spec" \
        "$g_bio_or_dio" "$rand_option" "$run_to_completion_option" \
        "$sweep_write_only" "$sweep_write_no_read" "$sweep_read_from"; then
    echo "Error: failed to reify executions" >&2
    exit 1
fi

[[ -z "${ELBENCHO_BATCH_PREPARE_DIR:-}" ]] || exit 0

if [[ -n "${KUBECTL_ENABLED:-}" ]]; then
    _source_kubectl_lifecycle_helpers || exit 1
    kubectl_submit_sweep "$OUTPUT_DIR" "$max_node_count" || exit 1
    exit 0
fi

# Dispatch: SLURM submits one coordinator sbatch and tails its log; SSH
# loops through executions on the local host with fresh per-execution
# host selection. Both abort on first FAILED so the user can fix and
# re-run with --resume.
if [[ -n "$SLURM_ENABLED" ]]; then
    dispatch_slurm_executions "$OUTPUT_DIR"
    exit $?
fi
if [[ -n "$SSH_ENABLED" ]]; then
    dispatch_ssh_executions "$OUTPUT_DIR"
    exit $?
fi
exit 0
