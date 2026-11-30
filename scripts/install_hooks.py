#!/usr/bin/env python3
"""Install the shared worktree pre-push hook."""
import os
import subprocess
import tempfile
from pathlib import Path

HOOK = r"""#!/bin/bash
# OpenPACS managed pre-push
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
py=python3
common_root="$(cd "$(git rev-parse --git-common-dir)/.." && pwd)"
[[ ! -x "$common_root/.venv/bin/python" ]] || py="$common_root/.venv/bin/python"
[[ ! -x .venv/bin/python ]] || py=.venv/bin/python
while read -r local_ref local_sha remote_ref remote_sha; do
    branch=${remote_ref#refs/heads/}
    if [[ "$remote_ref" != refs/heads/* || "$local_ref" != "$remote_ref" ]]; then
        echo "Push a named local branch to its matching remote branch." >&2
        exit 1
    fi
    case "$branch" in
        main|staging) continue ;;
        wt/*|ext/*) ;;
        *) echo "Invalid push branch: $branch" >&2; exit 1 ;;
    esac
    base=refs/remotes/origin/staging
    git show-ref --verify --quiet "$base" || base=refs/remotes/origin/main
    trusted=$(git rev-parse --verify "$base^{commit}")
    git show "$trusted:scripts/check_allowed_paths.py" > "$tmp/check.py"
    args=(--branch "$branch" --base "$(git merge-base "$trusted" "$local_sha")"
          --head "$local_sha" --trusted-ref "$trusted")
    [[ -z "${OPENPACS_WORKER_ACTOR:-}" ]] || args+=(--actor "$OPENPACS_WORKER_ACTOR")
    [[ -z "${OPENPACS_ISSUE_PATHS_FILE:-}" ]] || args+=(--issue-allowed-paths-file "$OPENPACS_ISSUE_PATHS_FILE")
    "$py" -I "$tmp/check.py" "${args[@]}"
done
if command -v gitleaks >/dev/null; then
    gitleaks git --config scripts/gitleaks.toml --redact --no-banner
fi
"""


def main():
    common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
    hook = Path(common) / "hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    if hook.is_symlink() or (hook.exists() and not hook.read_text().startswith(
            "#!/bin/bash\n# OpenPACS managed pre-push\n")):
        raise SystemExit(f"Existing custom hook at {hook}; installation stopped.")
    with tempfile.NamedTemporaryFile("w", dir=hook.parent, delete=False) as f:
        f.write(HOOK)
        os.fchmod(f.fileno(), 0o755)
    Path(f.name).replace(hook)
    print(f"Installed {hook}")


if __name__ == "__main__":
    main()
