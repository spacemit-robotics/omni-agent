#!/usr/bin/env bash
set -euo pipefail

module_dir="application/native/omni_agent"
build_dir="$(mktemp -d "${TMPDIR:-/tmp}/omni-speech-split-test.XXXXXX")"
trap 'rm -rf "${build_dir}"' EXIT

"${CXX:-c++}" -std=c++17 -O2 -Wall -Wextra -Werror \
  "${module_dir}/tests/speech_split_test.cpp" \
  "${module_dir}/src/speech_split.cpp" \
  -I"${module_dir}/include" \
  -o "${build_dir}/speech_split_test"

"${build_dir}/speech_split_test"
