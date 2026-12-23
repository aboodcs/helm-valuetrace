#!/usr/bin/env sh
# Puts (`install`) or takes away (`remove`) the `vt` shortcut for `helm valuetrace tui`.
# The folder is $VALUETRACE_BIN_DIR, else ~/.local/bin. Only a `vt` carrying the marker
# below is ever replaced or removed; any other `vt` is left alone. Never fails an install.
# Another program is also called `vt` (VirusTotal's command line): when a `vt` that is not
# ours is on PATH or in the folder, ours is not created and `helm valuetrace tui` still works.
# There is no Helm delete hook: Helm deletes the plugin folder before running it. Instead,
# ./uninstall-local.sh removes `vt`, and a `vt` left behind says how to remove it.
set -eu
MARKER='# managed-by: helm-valuetrace'
DIR="${VALUETRACE_BIN_DIR:-${HOME:-}/.local/bin}"
case "$DIR" in
  /*) ;;
  *) echo "vt: not installed (no absolute folder: set HOME or VALUETRACE_BIN_DIR)." >&2; exit 0 ;;
esac
VT="$DIR/vt"
ours() { [ -f "${1:-$VT}" ] && grep -qxF "$MARKER" "${1:-$VT}"; }

# The first `vt` on PATH that is not ours, if any.
foreign_on_path() {
  rest="${PATH:-}:"
  while [ -n "$rest" ]; do
    entry="${rest%%:*}"
    rest="${rest#*:}"
    [ -n "$entry" ] || continue
    if { [ -e "$entry/vt" ] || [ -L "$entry/vt" ]; } && ! ours "$entry/vt"; then
      echo "$entry/vt"
      return 0
    fi
  done
  return 1
}

case "${1:-}" in
  install)
    if [ -e "$VT" ] || [ -L "$VT" ]; then
      if ! ours; then
        echo "vt: $VT already exists and is not from Helm ValueTrace; not replacing it." >&2
        echo "vt: use 'helm valuetrace tui' instead." >&2
        exit 0
      fi
    fi
    if OTHER="$(foreign_on_path)"; then
      if grep -q 'valuetrace_tui' "$OTHER" 2>/dev/null; then
        echo "vt: $OTHER (from 'pip install helm-valuetrace') already opens the terminal app; leaving it." >&2
      else
        echo "vt: another program called vt is on your PATH ($OTHER), perhaps VirusTotal's;" >&2
        echo "vt: not creating ours, so that one keeps working. Use 'helm valuetrace tui' instead." >&2
      fi
      exit 0
    fi
    mkdir -p "$DIR" 2>/dev/null || { echo "vt: cannot create $DIR; not installed." >&2; exit 0; }
    TMP="$(mktemp "$DIR/.vt.XXXXXX" 2>/dev/null)" || { echo "vt: cannot write to $DIR; not installed." >&2; exit 0; }
    {
      echo '#!/usr/bin/env sh'
      echo "$MARKER"
      cat <<'LAUNCHER'
# `vt` opens the ValueTrace terminal app: the same as `helm valuetrace tui`.
if ! helm plugin list 2>/dev/null | grep -q '^valuetrace[[:space:]]'; then
  echo "vt: the Helm ValueTrace plugin is not installed, so there is nothing to open." >&2
  echo "vt: install it again, or remove this shortcut: rm \"$0\"" >&2
  exit 1
fi
exec helm valuetrace tui "$@"
LAUNCHER
    } > "$TMP"
    chmod 755 "$TMP"
    mv -f "$TMP" "$VT"
    echo "vt: installed $VT (runs 'helm valuetrace tui')."
    case ":${PATH:-}:" in
      *":$DIR:"*) ;;
      *)
        echo "vt: $DIR is not on your PATH, so 'vt' alone will not be found yet. Add it with:" >&2
        echo "vt:   echo 'export PATH=\"$DIR:\$PATH\"' >> ~/.profile   (then open a new terminal)" >&2
        echo "vt: or run it as $VT" >&2
        ;;
    esac
    ;;
  remove)
    if ours; then
      rm -f -- "$VT"
      echo "vt: removed $VT."
    fi
    ;;
  *)
    echo "usage: vt-launcher.sh install|remove" >&2
    exit 1
    ;;
esac
