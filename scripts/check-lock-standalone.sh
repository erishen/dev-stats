#!/usr/bin/env bash
# 在"独立副本"里校验仓内的 uv.lock。
#
# 为什么非要副本：本地这个仓是 work/python uv workspace 的成员，站在仓里跑
# `uv lock --check` 校验的是上一层的工作区锁（会报 "Resolved 18 packages"），
# 而 CI 独立 clone 时用的是仓里的 uv.lock（17 个包）—— 两者不是同一份文件，
# 在仓里核对只会得到误导性的结论。这个脚本就是那个副本，用完即清。
#
# 只校验、不写回：要重锁请自己按 README 的流程在副本里 `uv lock`，再人工把
# uv.lock 换进仓库（新锁是仓里的交付物，脚本不替你改）。
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
src=$(pwd)

uv_version=$(uv --version | awk '{print $2}')
case "$uv_version" in
  0.7.*) ;;
  *)
    echo "警告：本机 uv 是 ${uv_version}，CI 钉的是 0.7.20。" >&2
    echo "      新版 uv 写出的锁是 revision 5，CI 的 uv lock --check 会直接判红；" >&2
    echo "      校验结论仅供参考，重锁请用 0.7.20。" >&2
    ;;
esac

tmp=$(mktemp -d "${TMPDIR:-/tmp}/dev-stats-lock.XXXXXX")
trap 'rm -rf "$tmp"' EXIT  # 只清理自己建的临时目录
rsync -a --exclude .git --exclude .venv --exclude output \
  --exclude .pytest_cache --exclude .ruff_cache "$src/" "$tmp/"

# 副本必须真的"独立"：上层若还有 workspace 的 pyproject/uv.lock，校验又跑到别处去了
for up in pyproject.toml uv.lock; do
  if [ -e "$tmp/../$up" ]; then
    echo "错误：副本上层存在 ${up}，不是独立副本（${tmp}）" >&2
    exit 1
  fi
done

cd "$tmp"
UV_DEFAULT_INDEX=https://pypi.org/simple uv lock --check
echo "OK：uv.lock 与 pyproject.toml 在独立副本里一致（$(grep -c '^\[\[package\]\]' uv.lock) 个包，uv ${uv_version}）"
