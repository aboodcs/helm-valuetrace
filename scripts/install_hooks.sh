#!/bin/sh
# Install the pre-push check (scripts/pre_push_scan.py) in this repository only.
# It refuses pushes to a remote that is not allowed, and pushes that carry a secret or a
# forbidden file. Allow a GitHub repository once per clone:
#   git config --add valuetrace.allowedRemote OWNER/NAME
# Run it from the root of the repository.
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
