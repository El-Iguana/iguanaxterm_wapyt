#!/usr/bin/env bash
# Local install on Linux: IguanaXterm as a desktop app for one person on this
# computer (INSTALL.md, section 13). Needs uv and npm; RDP sites need podman.
#
#   desktop/install.sh                     install, or update over an older one
#   desktop/install.sh --import VOLUME     ... with a server container's data
#   desktop/install.sh --import FILE.tgz   ... with a backup's data
#   desktop/install.sh --uninstall         remove the app, keep the data
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for tool in uv npm; do
  command -v "$tool" >/dev/null || { echo "$tool not found (brew install $tool)" >&2; exit 1; }
done
exec uv run --no-project --python 3.13 python "$HERE/install.py" "$@"
