#!/usr/bin/env bash
# Run from a trusted checkout or use the verified, self-contained Release asset.
set -Eeuo pipefail
umask 027
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset CDPATH PYTHONPATH PYTHONHOME
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
# The packager embeds only the Python controller and its fixed unit templates.
embedded=''
if ! command -v python3 >/dev/null; then
  for option in "$@"; do
    case "$option" in --dry-run|-h|--help)
      echo 'sudo ./install.sh production     # 主生产机，安装后通过 Web 配置'
      echo '生产机可选 --local-only | --domain dashboard.example.com | --public-origin https://dashboard.example.com'
      echo 'sudo ./install.sh research       # 独立研究机，安装后连接 Google Drive'
      echo '高级选项  sudo ./install.sh [--version vX.Y.Z] [--root /var/lib/fertile] [--setup [--with-gateway]] [--dry-run]'
      echo "默认需要签名包。隔离验收可在受信、已审核且已推送的总仓根目录运行 sudo ./install.sh --from-source --commit \"\$(git rev-parse HEAD)\"。"
      echo '正式离线包使用 production --package-dir /绝对目录，已登记旧实例可使用 production --migrate-controller。'
      echo '离线演练须同时指定 --version、--commit、--candidate-dir 和 --trust-key。'
      echo '主生产机可用 --setup 启用本机配置页，--with-gateway 同时准备只读 IB Gateway。'
      echo '系统缺少 python3，安装时将由 apt 准备。尚未预检主机和制品。'; exit 0 ;;
    esac
  done
  for option in "$@"; do
    case "$option" in --package-dir|--package-dir=*)
      echo '离线安装前请先从可信系统源准备 Python 3 和 CA 证书。' >&2; exit 1 ;;
    esac
  done
  (( EUID == 0 )) || { echo '请使用 sudo ./install.sh' >&2; exit 1; }
  # shellcheck disable=SC1091
  source /etc/os-release
  [[ $(uname -m) == x86_64 && ( $ID:$VERSION_ID == debian:12 || $ID:$VERSION_ID == ubuntu:24.04 ) ]] ||
    { echo '仅支持 Debian 12 和 Ubuntu 24.04 x86_64' >&2; exit 1; }
  say() {
    # Bash assigns an unexported TERM=dumb when none was given; read the caller's.
    local locale=${LC_ALL:-${LC_CTYPE:-${LANG:-}}} term
    term=$(printenv TERM || true)
    if [[ $term == dumb || $term == linux ]] || [[ -n $locale && ! $locale =~ [Uu][Tt][Ff]-?8 ]]; then
      echo "$2" >&2
    else
      echo "$1" >&2
    fi
  }
  # Wait up to 600 seconds in total while another package manager, such as
  # unattended-upgrades, holds an apt or dpkg lock. Never remove lock files.
  apt_deadline=$((SECONDS + 600)) apt_waiting=''
  apt_wait() {
    local err status holder
    err=$(mktemp)
    until LC_ALL=C.UTF-8 LANGUAGE='' DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 "$@" 2>"$err"; do
      status=$?
      if (( status != 100 )) ||
        ! grep -Eq 'Could not get lock|Unable to acquire the dpkg frontend lock|Unable to lock (directory|the administration directory)' "$err" ||
        grep -Eq 'Permission denied|are you root\?|dpkg was interrupted' "$err"; then
        cat "$err" >&2; rm -f -- "$err"; exit "$status"
      fi
      holder=$(sed -n 's/.*held by process \([0-9]*\) (\([A-Za-z0-9_.+-]*\)).*/\2 (PID \1)/p' "$err" | head -n 1)
      holder=${holder:-apt/dpkg}
      if (( SECONDS >= apt_deadline )); then
        cat "$err" >&2; rm -f -- "$err"
        say "等待软件包锁已达 600 秒，$holder 仍在占用。请等系统更新结束后重新执行原命令，不要删除锁文件或结束更新进程。" \
          "Package lock still held by $holder after 600s. Rerun after system updates finish; do not delete lock files or kill the update process."
        exit "$status"
      fi
      if [[ -z $apt_waiting ]]; then
        say "$holder 正在占用软件包锁，最多等待 600 秒，释放后自动继续。不会删除锁文件、结束进程或停用系统更新。" \
          "$holder holds the package lock. Waiting up to 600s and continuing automatically; lock files, processes and system updates are left untouched."
        apt_waiting=1
      fi
      sleep 5
    done
    cat "$err" >&2; rm -f -- "$err"
    [[ -z $apt_waiting ]] || say '软件包锁已释放，继续执行。' 'Package lock released, continuing.'
    apt_waiting=''
  }
  apt_wait -o APT::Update::Error-Mode=any update
  apt_wait install -y --no-install-recommends python3 ca-certificates
fi
if [[ -z $embedded ]]; then
  exec /usr/bin/python3 -I -B "$PWD/scripts/fertile_admin.py" install "$@"
fi
controller=$(mktemp -d /tmp/fertile-installer.XXXXXXXX)
trap 'rm -rf -- "$controller"' EXIT
# tar creates implicit parent directories. A restrictive caller umask must
# not prevent the service account from reading the public, trusted helpers.
(umask 022; printf '%s' "$embedded" | base64 --decode | tar -xz -C "$controller")
chmod 755 "$controller"
/usr/bin/python3 -I -B "$controller/scripts/fertile_admin.py" install "$@"
