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

"""nv-netbench.sh and its helpers exit nonzero when any netbench run fails."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BASH = shutil.which("bash") or "/bin/bash"
_NETWORK = "storage-tests/network"
_LAUNCHER = f"{_NETWORK}/nv-netbench.sh"
_SSH_DISPATCHER = f"{_NETWORK}/ssh/_nv-netbench.sh"
_SCRIPTLET = f"{_NETWORK}/ssh/_nv-netbench-remote-scriptlet.sh"
_SBATCH = f"{_NETWORK}/sbatch/_nv-netbench.sh"
_LIBRARY = "lib/_netbench_functions.sh"
_DATESTAMP = "20260101Z000000"
_ALL_RUNS = ["1 1", "1 2", "2 1", "2 2"]
_STOP_SERVICE = "stop_elbencho_service"

# Stands in for lib/_netbench_functions.sh: record each run, fail the chosen one.
_FAKE_LIBRARY = """
run_netbench_half_half() {
    echo "$iteration $thread_count" >> "$CALLS"
    [[ "$iteration $thread_count" != "${FAIL_RUN:-}" ]]
}
"""


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    path.chmod(0o755)


def _checkout(tmp_path: Path, env_body: str = "") -> Path:
    """Copy the real scripts beside a minimal env.sh."""
    base = tmp_path / "checkout"
    for directory in ("lib", _NETWORK):
        shutil.copytree(_REPO_ROOT / directory, base / directory)
    (base / "env.sh").write_text(
        f"""
SCALE_TEST_BASE='{base}'
source "$SCALE_TEST_BASE/lib/env_functions.sh"
RESULTS_DIR='{tmp_path}/results'
ELBENCHO=elbencho
NETBENCH_THREADS=(1 2)
NETBENCH_ITERATIONS=2
NETBENCH_PORT=12865
NETBENCH_BLOCKSIZE=1M
NETBENCH_RESPSIZE=4K
NETBENCH_HOST_NIC_GBPS=100
NETBENCH_TARGET_RUNTIME=20
sleep() {{ :; }}
{env_body}
""",
        encoding="utf-8",
    )
    return base


def _run(tmp_path: Path, args: list, cwd: Path, **env) -> subprocess.CompletedProcess:
    path = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("SLURM_")}
    return subprocess.run(
        [_BASH, *map(str, args)],
        check=False,
        cwd=cwd,
        text=True,
        capture_output=True,
        env={**inherited, "PATH": path, "CALLS": str(tmp_path / "calls"), **env},
        timeout=60,
    )


def _calls(tmp_path: Path) -> list:
    return (tmp_path / "calls").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("failed", ("", "AtoB", "BtoA"))
def test_unidirectional_runs_both_directions_and_reports_failure(tmp_path, failed):
    _executable(
        tmp_path / "bin/elbencho",
        """
while [[ "$1" != --resfile ]]; do shift; done
direction=${2##*_}
direction=${direction%.out}
echo "$direction" >> "$CALLS"
[[ "$direction" != "$FAIL_DIRECTION" ]] || exit 7
""",
    )
    script = f"""
source '{_REPO_ROOT / _LIBRARY}'
wait_for_services_reachable() {{ :; }}
run_netbench_half_half
"""
    result = _run(
        tmp_path,
        ["-c", script],
        tmp_path,
        FAIL_DIRECTION=failed,
        ELBENCHO="elbencho",
        SSH_NODELIST="a,b",
        NETBENCH_PORT="1",
        NETBENCH_BLOCKSIZE="1M",
        NETBENCH_RESPSIZE="4K",
        NETBENCH_HOST_NIC_GBPS="100",
        NETBENCH_TARGET_RUNTIME="20",
        output_dir=f"netbench-half-{_DATESTAMP}",
        thread_count="1",
        iteration="1",
        bidirectional="false",
    )
    assert _calls(tmp_path) == ["AtoB", "BtoA"]
    assert (result.returncode != 0) == bool(failed), result.stderr
    assert ("netbench complete" in result.stdout) != bool(failed)
    assert result.stderr.count("failed with exit code 7") == bool(failed)


@pytest.mark.parametrize("failed_run", ("", "1 1"))
def test_remote_scriptlet_finishes_the_sweep(tmp_path, failed_run):
    (tmp_path / "_netbench_functions.sh").write_text(_FAKE_LIBRARY, encoding="utf-8")
    result = _run(
        tmp_path,
        [_REPO_ROOT / _SCRIPTLET, "out", "false", "a,b", "1", "1M", "4K"]
        + ["100", "20", "2", "1,2"],
        tmp_path,
        FAIL_RUN=failed_run,
    )
    assert _calls(tmp_path) == _ALL_RUNS
    assert (result.returncode != 0) == bool(failed_run), result.stderr
    assert ("sweep complete" in result.stdout) != bool(failed_run)
    assert ("1 of 4 netbench runs failed" in result.stderr) == bool(failed_run)


@pytest.mark.parametrize("failed_run", ("", "1 2"))
def test_sbatch_script_stops_services_then_fails(tmp_path, failed_run):
    base = _checkout(
        tmp_path,
        """
scontrol() { printf 'a\\nb\\n'; }
getent() { :; }
start_elbencho_services_srun() { echo 1; }
check_elbencho_services_srun() { :; }
stop_elbencho_services_srun() { echo "stop $1" >> "$CALLS"; }
""",
    )
    (base / _LIBRARY).write_text(_FAKE_LIBRARY, encoding="utf-8")
    result = _run(
        tmp_path,
        [base / _SBATCH, tmp_path / f"netbench-half-{_DATESTAMP}", "false"],
        base,
        FAIL_RUN=failed_run,
        SLURM_JOB_ID="1",
        SLURM_SUBMIT_DIR=str(base),
        SLURM_JOB_NUM_NODES="2",
        SLURM_JOB_NODELIST="a,b",
    )
    # Initial cleanup, every run, then the final stop.
    assert _calls(tmp_path) == ["stop ", *_ALL_RUNS, "stop 1"]
    assert (result.returncode != 0) == bool(failed_run), result.stderr
    assert ("sweep complete" in result.stdout) != bool(failed_run)


# Fake ssh: the last arguments are the remote command; scriptlets arrive on stdin.
_FAKE_SSH = f"""
if [[ "$*" == *"tar -czf"* ]]; then
    case "$FAILURE" in
        remote-tar) exit 2 ;;
        extract) echo not-an-archive ;;
        *) tar -czf - -T /dev/null ;;
    esac
    exit 0
fi
script=$(cat)
case "$script" in
    *run_netbench_half_half*) [[ "$FAILURE" != netbench ]] || exit 1 ;;
    *{_STOP_SERVICE}*) echo {_STOP_SERVICE} >> "$CALLS" ;;
    *) echo 123 ;;
esac
"""

# Blank one rc file after the real run_ssh_single writes it.
_GARBLE_RC = """
eval "real_$(declare -f run_ssh_single)"
run_ssh_single() {
    real_run_ssh_single "$@"
    [[ "${2##*/}" != "$FAILURE" ]] || echo garbled > "$2"
}
"""


@pytest.mark.parametrize(
    "failure", ("", "netbench", "remote-tar", "extract", "netbench.rc", "tar.rc")
)
def test_ssh_dispatcher_exit_status(tmp_path, failure):
    base = _checkout(tmp_path, _GARBLE_RC)
    _executable(tmp_path / "bin/ssh", _FAKE_SSH)
    output = tmp_path / f"netbench-half-{_DATESTAMP}"
    output.mkdir()
    result = _run(
        tmp_path,
        [base / _SSH_DISPATCHER, output, "false"],
        base / _NETWORK,
        FAILURE=failure,
        SSH_NODELIST="a,b",
    )
    assert (result.returncode != 0) == bool(failure), result.stderr
    assert _calls(tmp_path) == [_STOP_SERVICE] * 2


def _launch(tmp_path: Path, env_body: str, **env) -> subprocess.CompletedProcess:
    base = _checkout(
        tmp_path,
        f"""
elbencho_check_binary_version() {{ :; }}
{env_body}
""",
    )
    _executable(
        base / _SSH_DISPATCHER,
        'echo "$NODES" >> "$CALLS"\n[[ "$NODES" != "${FAIL_NODES:-}" ]]\n',
    )
    return _run(tmp_path, [base / _LAUNCHER, "--nodes", "2,3,4"], base, **env)


@pytest.mark.parametrize("failed_nodes", ("", "2"))
def test_launcher_over_ssh_continues_after_a_failure(tmp_path, failed_nodes):
    result = _launch(
        tmp_path,
        """
SSH_ENABLED=1
SLURM_ENABLED=
ensure_all_ssh_nodes_can_elbencho() { :; }
choose_N_ssh_hosts() { export NODES=$1; }
""",
        FAIL_NODES=failed_nodes,
    )
    assert _calls(tmp_path) == ["2", "3", "4"]
    assert (result.returncode != 0) == bool(failed_nodes), result.stderr


@pytest.mark.parametrize("failed_job", ("", "101", "102", "103"))
def test_launcher_over_slurm_judges_every_job(tmp_path, failed_job):
    _executable(
        tmp_path / "bin/sbatch",
        'echo >> "$CALLS"\necho $((100 + $(wc -l < "$CALLS")))\n',
    )
    _executable(
        tmp_path / "bin/sacct",
        """
state=COMPLETED
[[ "$2" != "$FAILED_JOB" ]] || state=FAILED
echo "$2|$state"
""",
    )
    result = _launch(
        tmp_path,
        """
SSH_ENABLED=
SLURM_ENABLED=1
build_sbatch_cmd() { sbatch_cmd=(sbatch); }
print_slurm_node_warnings() { :; }
tail() { :; }
""",
        FAILED_JOB=failed_job,
    )
    assert len(_calls(tmp_path)) == 3
    assert (result.returncode != 0) == bool(failed_job), result.stderr
    if failed_job in ("101", "102"):
        assert f"netbench job {failed_job}" in result.stderr
