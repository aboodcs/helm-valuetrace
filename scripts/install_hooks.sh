#!/bin/sh
# Install the pre-push check (scripts/pre_push_scan.py) in this repository only.
# It refuses pushes to any remote except the pilot and observer repositories, and pushes
# that carry a secret. Run it from the root of the repository.
set -eu
top=$(git rev-parse --show-toplevel)
hooks=$(git rev-parse --git-path hooks)
mkdir -p "$hooks"
cat > "$hooks/pre-push" <<HOOK
#!/bin/sh
exec python3 "$top/scripts/pre_push_scan.py" "\$@"
HOOK
chmod 755 "$hooks/pre-push"
echo "installed $hooks/pre-push"
