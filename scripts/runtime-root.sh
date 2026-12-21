#!/usr/bin/env bash
# Keep the lookup order in sync with runtime_root.py.
fertile_root() {
  if [[ -n ${FERTILE_ROOT:-} ]]; then
    printf '%s\n' "$FERTILE_ROOT"
  elif [[ -n ${FERTILE_BOX_HOME:-} ]]; then
    printf '%s/fertile\n' "${FERTILE_BOX_HOME%/}"
  elif [[ ${FERTILE_PROFILE:-} == stable ]]; then
    printf '%s\n' /var/lib/fertile
  else
    printf '%s\n' /home/box/fertile
  fi
}

# A root may share a toolchain with another instance, never its runtime data.
# Supervisor creates the default replay subdirectory only under an existing data root.
fertile_prepare_runtime_dirs() {
  local root=${1:?expected an initialized runtime root}
  [[ "$root" == /* && "$root" != / && -d "$root" ]] || {
    printf 'Invalid runtime root: %s\n' "$root" >&2
    return 1
  }
  mkdir -p -- "$root"/{logs,run,data}
}
