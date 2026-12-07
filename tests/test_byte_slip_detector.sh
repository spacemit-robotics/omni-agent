#!/usr/bin/env bash
set -euo pipefail

module_dir="application/native/omni_agent"
build_dir="$(mktemp -d "${TMPDIR:-/tmp}/omni-byte-slip-test.XXXXXX")"
trap 'rm -rf "${build_dir}"' EXIT

"${CXX:-c++}" -std=c++17 -O2 -Wall -Wextra -Werror \
  "${module_dir}/tests/byte_slip_detector_test.cpp" \
  -I"${module_dir}/include" \
  -o "${build_dir}/byte_slip_detector_test"

"${build_dir}/byte_slip_detector_test"
