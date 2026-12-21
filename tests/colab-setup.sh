#!/usr/bin/env bash
# 在已检出 finance 的 CI 里验证真实安装包，研究测试仅使用合成输入和本地替身。
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export HOME="$scratch/home" FERTILE_ROOT="$scratch/controller"
mkdir "$HOME"
bash scripts/dev.sh setup-colab
UV_OFFLINE=1 bash scripts/dev.sh setup-colab
# A developer may already have sourced the full-stack env.sh.
UV_PYTHON_PREFERENCE=only-managed UV_OFFLINE=1 bash scripts/dev.sh setup-colab
bash scripts/dev.sh doctor colab
[[ ! -e $HOME/.config/colab-cli && ! -e $HOME/.config/rclone ]]
[[ ! -e $FERTILE_ROOT/env.sh && ! -e $FERTILE_ROOT/data ]]
# shellcheck source=/dev/null
source "$FERTILE_ROOT/colab-env.sh"
for command in python3 colab rclone; do
  [[ $(command -v "$command") == "$FERTILE_ROOT/tools/colab/"* ]]
done
cd finance
PYTHONPATH=python:tests python3 -B -S -m unittest test_research_runner test_research_colab -q
