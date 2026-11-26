#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
MODULE_DIR="${SCRIPT_DIR}/omniscient_c4d_bridge"

SDK_ROOT="${C4D_SDK_ROOT:-$HOME/SDKs/Maxon/Cinema4D/current}"
BUILD_DIR="${C4D_BUILD_DIR:-${SCRIPT_DIR}/_sdk_build_xcode}"
CUSTOM_PATHS_FILE="${BUILD_DIR}/custom_paths.txt"
TARGET_NAME="omniscient_c4d_bridge"
OUTPUT_XLIB="${BUILD_DIR}/bin/Release/plugins/${TARGET_NAME}/${TARGET_NAME}.xlib"
DEST_DIR="${REPO_ROOT}/Omniscient/native"
DEST_XLIB="${DEST_DIR}/${TARGET_NAME}.xlib"
STAGED_PLUGIN_ROOT="${REPO_ROOT}/Omniscient/native_plugin"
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

BUILD_ARCH="${C4D_BUILD_ARCH:-arm64}"
EXTRA_CXX_FLAGS="${C4D_EXTRA_CXX_FLAGS:--Wno-invalid-specialization}"

cmake -S "${SDK_ROOT}" \
  -B "${BUILD_DIR}" \
  -G Xcode \
  -DCMAKE_CXX_COMPILER="$(xcrun --find clang++)" \
  -DCMAKE_OSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-13.0}" \
  -DCMAKE_OSX_ARCHITECTURES="${BUILD_ARCH}" \
  -DCMAKE_CXX_FLAGS="${EXTRA_CXX_FLAGS}" \
  -DMAXON_SDK_CUSTOM_PATHS_FILE="${CUSTOM_PATHS_FILE}"

cmake --build "${BUILD_DIR}" --config Release --target "${TARGET_NAME}" -- \
  ARCHS="${BUILD_ARCH}" \
  ONLY_ACTIVE_ARCH=NO \
  OTHER_CPLUSPLUSFLAGS="\$(inherited) ${EXTRA_CXX_FLAGS}" \
  OTHER_LDFLAGS="\$(inherited) -framework Accelerate"

if [[ ! -f "${OUTPUT_XLIB}" ]]; then
  echo "Build succeeded but output not found: ${OUTPUT_XLIB}" >&2
  exit 1
fi

mkdir -p "${DEST_DIR}"
# Never overwrite the inode of a Mach-O image which C4D may have mapped.
# macOS can retain its old code-signature pages and kill later readers of
# the replaced contents. A rename also leaves existing hosts on their image.
stage_xlib() {
  local destination="$1"
  local temporary
  temporary="$(mktemp "${destination}.XXXXXX")"
  if ! cp "${OUTPUT_XLIB}" "${temporary}"; then
    rm -f "${temporary}"
    return 1
  fi
  mv -f "${temporary}" "${destination}"
}
stage_xlib "${DEST_XLIB}"
mkdir -p "${STAGED_PLUGIN_DIR}"
stage_xlib "${STAGED_PLUGIN_DIR}/${TARGET_NAME}.xlib"
rm -rf "${STAGED_PLUGIN_DIR}/res"
cp -R "${MODULE_DIR}/res" "${STAGED_PLUGIN_DIR}/res"

echo "Installed ${DEST_XLIB}"
echo "Staged plugin folder ${STAGED_PLUGIN_DIR} (contains xlib + res)"
