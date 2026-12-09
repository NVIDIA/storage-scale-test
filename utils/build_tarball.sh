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

set -uo pipefail

_warn() {
    echo "WARNING: $*" >&2
    return 0
}

_error() {
    echo "Error: $*" >&2
    return 0
}

# Leave staged elbencho binaries known to be below the floor out of the
# archive; one whose version cannot be determined here ships with a warning.
prune_staged_elbencho() {
    local name path found
    for name in elbencho elbencho.aarch64; do
        path="$1/utils/$name"
        [[ -f "$path" ]] || continue
        found=$(elbencho_version_of_binary "$path") || found=""
        if elbencho_version_tuple "$found" >/dev/null; then
            elbencho_version_at_least "$found" "$ELBENCHO_MIN_VERSION" && continue
            if ! rm -f -- "$path" "$path.version" \
                    || [[ -e "$path" || -e "$path.version" ]]; then
                _error "Failed to remove below-floor utils/$name from staging"
                return 1
            fi
            _warn "The tarball lacks utils/$name: it is elbencho $found, below ${ELBENCHO_MIN_VERSION}."
        else
            _warn "Cannot verify the version of utils/$name on this host; it ships anyway and is checked at run time."
        fi
    done
    return 0
}

_detect_tar_cmd() {
    if type -P gtar >/dev/null 2>&1; then
        echo "gtar"
    else
        echo "tar"
    fi
    return 0
}

# Work back to find root of tree
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" &>/dev/null && pwd) || {
    _error "Failed to determine script directory"
    exit 1
}
if [[ ! -d "${SCRIPT_DIR}" ]]; then
    _error "Script directory '${SCRIPT_DIR}' does not exist"
    exit 1
fi
readonly SCRIPT_DIR
# shellcheck source=lib/project_version.sh
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../lib/project_version.sh" || exit 1
# shellcheck source=lib/_platform_functions.sh
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../lib/_platform_functions.sh" || exit 1
project_version_option "${SCRIPT_DIR}/.." "$@"

# Change dir to just inside our tree
cd "${SCRIPT_DIR}/.." || exit
SOURCE_TREE_ROOT=$(pwd -P) || exit 1
readonly SOURCE_TREE_ROOT

# Capture our tree's dir name (no assumptions)
TREE_DIR_NAME="$(basename "$(pwd)")"

cd .. || exit

# We do NOT commit binaries into git. Any static binaries in the
# tree will get used (acting as a cache) unless "--force-download" is given.
# Failing to reach upstream sources warns but does not prevent tarball creation.

UTILS_DIR="${SCRIPT_DIR}" # this script is in utils/

check_warp_binaries() {
    local missing=()
    local binary_path

    for binary_path in "${UTILS_DIR}/warp" "${UTILS_DIR}/warp.aarch64"; do
        if [[ ! -x "${binary_path}" ]]; then
            missing+=("utils/${binary_path##*/}")
        fi
    done

    if [[ "${#missing[@]}" -eq 0 ]]; then
        echo "  found existing warp binaries (utils/warp and utils/warp.aarch64)"
        return 0
    fi

    _warn "Missing Warp binary/binaries: ${missing[*]}"
    _warn "The tarball will still be created, but object storage testing will not work without Warp."
    _warn "Build Warp first from the NVIDIA fork (the tooling expects this fork), for example:"
    _warn "  ./utils/build/build_warp_from_source.sh"
    return 0
}

s3test_needs_build() {
    local source_path="${UTILS_DIR}/build/s3-test.c"
    local binary_path

    if [[ ! -f "${source_path}" ]]; then
        return 1
    fi

    for binary_path in "${UTILS_DIR}/s3test" "${UTILS_DIR}/s3test.aarch64"; do
        if [[ ! -x "${binary_path}" || "${source_path}" -nt "${binary_path}" ]]; then
            return 0
        fi
    done

    return 1
}

check_s3test_binaries() {
    local source_path="${UTILS_DIR}/build/s3-test.c"
    local build_script="${UTILS_DIR}/build/build_s3test_from_source.sh"
    local arch
    local binary_path
    local display_arch
    local failed=0

    if [[ ! -f "${source_path}" ]]; then
        _warn "Missing s3test source file: ${source_path}"
        _warn "Object storage testing will not work without s3test."
        return 0
    fi

    if s3test_needs_build; then
        if [[ ! -x "${build_script}" ]]; then
            _warn "Missing executable s3test build script: ${build_script}"
        else
            echo "Building s3test binaries from source..."
            if ! "${build_script}"; then
                _warn "s3test build script reported one or more build failures."
            fi
        fi
    fi

    for arch in amd64 arm64; do
        case "${arch}" in
            amd64)
                binary_path="${UTILS_DIR}/s3test"
                display_arch="x86_64"
                ;;
            arm64)
                binary_path="${UTILS_DIR}/s3test.aarch64"
                display_arch="aarch64"
                ;;
        esac

        if [[ -x "${binary_path}" && ! "${source_path}" -nt "${binary_path}" ]]; then
            echo "  found current s3test binary for ${display_arch}: utils/${binary_path##*/}"
        else
            _warn "s3test for ${display_arch} is missing or older than utils/build/s3-test.c."
            _warn "Object storage testing will not work on ${display_arch} systems without utils/${binary_path##*/}."
            failed=1
        fi
    done

    return "${failed}"
}

# Command-line argument processing
usage() {
    cat <<EOF
Usage: $(basename "$0") [--force-download] [--obj-auth-file PATH ...] [--help | -h]

Options:
  --force-download   Force (re-)download of the elbencho binaries, even if present.
  --obj-auth-file PATH
                     Exclude this credential file and all its in-tree aliases.
                     Repeat for multiple files; relative paths use the source root.
                     An inherited OBJ_AUTH_FILE also declares a credential file;
                     it is ignored if no such file exists.
  -h, --help         Display this help message and exit.
  --version          Print the project version and exit.

No credential arguments are required, and env.sh is never executed.
The default .obj_auth and its aliases are always excluded when present,
including without configuration or Git metadata.
EOF
}

validate_credential_files() {
    local index path
    for index in "${!credential_files[@]}"; do
        path=${credential_files[$index]}
        [[ "$path" == /* ]] || path="$SOURCE_TREE_ROOT/$path"
        if [[ ! -f "$path" ]]; then
            _error "Object credential path must resolve to a regular file: $path"
            return 1
        fi
        credential_files[index]=$path
    done
}

capture_credential_names() {
    local listing candidate credential
    [[ ${#credential_files[@]} -gt 0 ]] || return 0
    listing=$(mktemp) || return 1
    if ! find "$SOURCE_TREE_ROOT" \( -type f -o -type l \) -print0 > "$listing"; then
        rm -f -- "$listing"
        _error "Failed to inspect source files for credential aliases"
        return 1
    fi
    while IFS= read -r -d '' candidate; do
        for credential in "${credential_files[@]}"; do
            # -ef follows symlinks and compares device/inode, including hardlinks
            # and credential paths outside the source tree that alias files within.
            if [[ "$candidate" -ef "$credential" ]]; then
                credential_names+=("${candidate#"$SOURCE_TREE_ROOT"/}")
                break
            fi
        done
    done < "$listing"
    rm -f -- "$listing"
}

force_download=false
declare -a credential_files=() credential_names=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --force-download)
            force_download=true
            shift
            ;;
        --obj-auth-file)
            if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
                _error "--obj-auth-file requires a file path"
                exit 1
            fi
            credential_files+=("$2")
            shift 2
            ;;
        --obj-auth-file=*)
            if [[ -z "${1#*=}" ]]; then
                _error "--obj-auth-file requires a file path"
                exit 1
            fi
            credential_files+=("${1#*=}")
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

# An inherited OBJ_AUTH_FILE often names a path on the launcher. A file that
# does not exist here cannot be shipped, so there is nothing to exclude.
if [[ -n "${OBJ_AUTH_FILE:-}" ]]; then
    inherited_credential=$OBJ_AUTH_FILE
    [[ "$inherited_credential" == /* ]] \
        || inherited_credential="$SOURCE_TREE_ROOT/$inherited_credential"
    if [[ -e "$inherited_credential" ]]; then
        credential_files+=("$OBJ_AUTH_FILE")
    else
        echo "Ignoring OBJ_AUTH_FILE; no such file: $inherited_credential"
    fi
fi
if [[ -f "$SOURCE_TREE_ROOT/.obj_auth" ]]; then
    credential_files+=("$SOURCE_TREE_ROOT/.obj_auth")
fi
validate_credential_files || exit 1
capture_credential_names || exit 1

PROJECT_VERSION=$(project_version "${SCRIPT_DIR}/..")
echo "Creating deployment tarball for storage-scale-test ${PROJECT_VERSION}..."

# Warp binaries are user-built from OSS source when object storage testing is needed.
# Warn if either architecture is missing, but keep building the tarball.
check_warp_binaries

# Build s3test from in-tree source when the binaries are missing or stale.
# If one architecture cannot be built, keep creating the tarball but warn that
# object storage testing will not work for that architecture.
check_s3test_binaries ||:

# A failed download only warns; other fetch errors stop the build.
fetch_args=()
[[ "$force_download" == false ]] || fetch_args+=(--force-download)
"${UTILS_DIR}/build/fetch_elbencho.sh" ${fetch_args[@]+"${fetch_args[@]}"}
fetch_rc=$?
if [[ "$fetch_rc" -eq 1 ]]; then
    _warn "A failed download keeps any existing binary; the tarball omits those below ${ELBENCHO_MIN_VERSION}."
elif [[ "$fetch_rc" -ne 0 ]]; then
    exit "$fetch_rc"
fi

# Warp source tarball validation removed -- warp is no longer bundled here.

echo "Creating final tarball..."

NOTICE_PATH="${TREE_DIR_NAME}/NOTICE"
if [[ ! -f "${NOTICE_PATH}" ]]; then
    _error "Missing required NOTICE file at ${NOTICE_PATH}"
    exit 1
fi

OUTPUT_TARBALL="storage-scale-test.tar.gz"
DEPLOY_DIR_NAME="storage-scale-test"
if [[ -d "$OUTPUT_TARBALL" ]]; then
    _error "Output archive path is a directory: $OUTPUT_TARBALL"
    exit 1
fi

# Detect tar command early (for use in final tarball creation)
# Mac users may install gtar using Brew; detect and use that if it's available
TAR_CMD="$(_detect_tar_cmd)"

# Use transform (GNU tar) or substitution (bsdtar) to ensure consistent top-level directory
if [[ "$($TAR_CMD --version)" =~ "GNU" ]]; then
    TAR_OPTS=(
        '--transform' "s|^${TREE_DIR_NAME}|${DEPLOY_DIR_NAME}|"
    )
else
    TAR_OPTS=(
        '-s' "/^${TREE_DIR_NAME}/${DEPLOY_DIR_NAME}/"
    )
fi

# NOTICE is at the repository root and must be included in every deployment tarball.
# It is picked up with the rest of the tree; no --exclude below may match it.
echo "  including NOTICE (third-party attribution)"

# Copy the tree into staging, stamp the copy with its version and checksums,
# and archive the stamped copy.
# Keep the final temporary archive on the output filesystem so mv replaces an
# existing archive atomically only after copying, sanitizing, and checking it.
staging=$(mktemp -d "$(pwd -P)/.storage-scale-test-build.XXXXXX") || exit 1
trap 'rm -rf "$staging"' EXIT
if ! $TAR_CMD cf - \
    "${TAR_OPTS[@]}" \
    --exclude=*.gz \
    --exclude=*.xz \
    --exclude=.git* \
    --exclude=.venv \
    --exclude=.vscode \
    --exclude=.DS_Store \
    --exclude=.pytest_cache \
    --exclude=__pycache__ \
    --exclude=*.png \
    --exclude=env.sh \
    --exclude=.obj_auth \
    --exclude=overrides \
    --exclude=results \
    --exclude=bin-amd64 \
    --exclude=bin-arm64 \
    --exclude=.ci-cache \
    --exclude=plans \
    --exclude=.venv-ci \
    --exclude=requirements-ci.txt \
    --exclude=.security-triage.yaml \
    --exclude=.agents \
    --exclude=.claude \
    --exclude=.cursor \
    --exclude=integration-tests \
    --exclude=docs \
    --exclude=tests \
    --exclude=tmp \
    --exclude=".pylintrc*" \
    --exclude=AGENTS.md \
    --exclude=CLAUDE.md \
    --exclude=pytest.ini \
    --exclude=pyrightconfig.json \
    --exclude=utils/build/*.c \
    --exclude=utils/build/*.log \
    --exclude=utils/build_tarball.sh \
    --exclude=utils/fix_up_developer_venv.sh \
    --exclude=static-binaries \
    "${TREE_DIR_NAME}" | $TAR_CMD xf - -C "$staging"; then
    _error "Failed to copy deployment source into staging"
    exit 1
fi

for credential_name in "${credential_names[@]}"; do
    credential_path="$staging/$DEPLOY_DIR_NAME/$credential_name"
    if ! rm -f -- "$credential_path" \
            || [[ -e "$credential_path" || -L "$credential_path" ]]; then
        _error "Failed to remove a credential alias from staging"
        exit 1
    fi
done
prune_staged_elbencho "$staging/$DEPLOY_DIR_NAME" || exit 1
if ! project_stamp "$staging/$DEPLOY_DIR_NAME" "$PROJECT_VERSION"; then
    _error "Failed to stamp deployment source"
    exit 1
fi
staged_archive="$staging/$OUTPUT_TARBALL"
if ! $TAR_CMD czf "$staged_archive" -C "$staging" "$DEPLOY_DIR_NAME"; then
    _error "Failed to create ${OUTPUT_TARBALL}"
    exit 1
fi

# Read the whole listing rather than piping into "grep -q": an early-exiting
# grep would SIGPIPE tar, which "set -o pipefail" reports as a build failure.
if ! archive_listing=$($TAR_CMD tzf "$staged_archive") \
        || ! grep -qxF "${DEPLOY_DIR_NAME}/NOTICE" <<< "$archive_listing"; then
    _error "${OUTPUT_TARBALL} does not contain ${DEPLOY_DIR_NAME}/NOTICE"
    exit 1
fi
if ! mv -f -- "$staged_archive" "$OUTPUT_TARBALL"; then
    _error "Failed to publish ${OUTPUT_TARBALL}"
    exit 1
fi

echo "You can now scp the file $(pwd)/${OUTPUT_TARBALL} to your slurm cluster or SSH client host."
