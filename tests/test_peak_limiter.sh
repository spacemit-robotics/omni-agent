#!/usr/bin/env bash
set -euo pipefail

module_dir="application/native/omni_agent"
build_dir="$(mktemp -d "${TMPDIR:-/tmp}/omni-peak-limiter-test.XXXXXX")"
trap 'rm -rf "${build_dir}"' EXIT

"${CXX:-c++}" -std=c++17 -O2 -Wall -Wextra -Werror \
  "${module_dir}/tests/peak_limiter_test.cpp" \
  -I"${module_dir}/include" \
  -o "${build_dir}/peak_limiter_test"

"${build_dir}/peak_limiter_test"
