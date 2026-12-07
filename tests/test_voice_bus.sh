#!/usr/bin/env bash
set -euo pipefail

module_dir="application/native/omni_agent"
# 用短路径：Unix socket 路径上限约 104~108 字节。
build_dir="$(mktemp -d /tmp/omni-bus.XXXXXX)"

cleanup() {
  rm -rf "${build_dir}"
}
trap cleanup EXIT

json_flags=()
if pkg-config --exists nlohmann_json 2>/dev/null; then
  read -r -a json_flags <<< "$(pkg-config --cflags nlohmann_json)"
elif [[ -f /opt/homebrew/include/nlohmann/json.hpp ]]; then
  json_flags=(-I/opt/homebrew/include)
fi

"${CXX:-c++}" -std=c++17 -Wall -Wextra -Werror -pthread \
  "${module_dir}/tests/voice_bus_test.cpp" \
  "${module_dir}/src/voice_bus.cpp" \
  -I"${module_dir}/include" \
  "${json_flags[@]}" \
  -o "${build_dir}/voice_bus_test"

mkdir -p "${build_dir}/run"
"${build_dir}/voice_bus_test" "${build_dir}/run"
