#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
MODULE_DIR="${SCRIPT_DIR}/omniscient_c4d_bridge"

SDK_ROOT="${C4D_SDK_ROOT:-$HOME/SDKs/Maxon/Cinema4D/current}"
BUILD_DIR="${SCRIPT_DIR}/_sdk_build_xcode"
CUSTOM_PATHS_FILE="${BUILD_DIR}/custom_paths.txt"
TARGET_NAME="omniscient_c4d_bridge"
OUTPUT_XLIB="${BUILD_DIR}/bin/Release/plugins/${TARGET_NAME}/${TARGET_NAME}.xlib"
DEST_DIR="${REPO_ROOT}/OmniscientImporter/native"
DEST_XLIB="${DEST_DIR}/${TARGET_NAME}.xlib"
STAGED_PLUGIN_ROOT="${REPO_ROOT}/OmniscientImporter/native_plugin"
STAGED_PLUGIN_DIR="${STAGED_PLUGIN_ROOT}/${TARGET_NAME}"

if [[ ! -d "${SDK_ROOT}" ]]; then
  echo "SDK root not found: ${SDK_ROOT}" >&2
  echo "Set C4D_SDK_ROOT to your Cinema 4D SDK root." >&2
  exit 1
fi

if [[ ! -f "${SDK_ROOT}/CMakeLists.txt" ]]; then
  echo "Invalid SDK root (missing CMakeLists.txt): ${SDK_ROOT}" >&2
  exit 1
fi

if [[ ! -d "${MODULE_DIR}" ]]; then
  echo "Native module directory not found: ${MODULE_DIR}" >&2
  exit 1
fi

mkdir -p "${BUILD_DIR}"
cat > "${CUSTOM_PATHS_FILE}" <<EOF
MODULE ${MODULE_DIR}
EOF

cmake -S "${SDK_ROOT}" \
  -B "${BUILD_DIR}" \
  -G Xcode \
  -DMAXON_SDK_CUSTOM_PATHS_FILE="${CUSTOM_PATHS_FILE}"

cmake --build "${BUILD_DIR}" --config Release --target "${TARGET_NAME}"

if [[ ! -f "${OUTPUT_XLIB}" ]]; then
  echo "Build succeeded but output not found: ${OUTPUT_XLIB}" >&2
  exit 1
fi

mkdir -p "${DEST_DIR}"
cp -f "${OUTPUT_XLIB}" "${DEST_XLIB}"
mkdir -p "${STAGED_PLUGIN_DIR}"
cp -f "${OUTPUT_XLIB}" "${STAGED_PLUGIN_DIR}/${TARGET_NAME}.xlib"
rm -rf "${STAGED_PLUGIN_DIR}/res"
cp -R "${MODULE_DIR}/res" "${STAGED_PLUGIN_DIR}/res"

echo "Installed ${DEST_XLIB}"
echo "Staged plugin folder ${STAGED_PLUGIN_DIR} (contains xlib + res)"
