#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: ms-teams currently supports macOS (reads Chromium/Teams cookie store + Keychain)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_HOME="${MS_TEAMS_HOME:-${TEAMS_CLI_HOME:-$HOME/.local/share/ms-teams}}"
BIN_DIR="${MS_TEAMS_BIN_DIR:-${TEAMS_CLI_BIN_DIR:-$HOME/.local/bin}}"
VENV_DIR="$INSTALL_HOME/venv"
PREFERRED_PYTHON="${PYTHON:-}"

TARGET="$BIN_DIR/ms-teams"
if [[ -e "$TARGET" || -L "$TARGET" ]]; then
  if [[ ! -L "$TARGET" || "$(readlink "$TARGET")" != "$VENV_DIR/bin/ms-teams" ]]; then
    echo "Refusing to overwrite an unrelated $TARGET. Choose MS_TEAMS_BIN_DIR." >&2
    exit 1
  fi
fi
mkdir -p "$INSTALL_HOME" "$BIN_DIR"

if command -v uv >/dev/null 2>&1; then
  UV_PY="${PREFERRED_PYTHON:-3.13}"
  echo "[1/4] Preparing virtualenv at $VENV_DIR via uv (Python $UV_PY) ..."
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    uv venv --no-project --python "$UV_PY" "$VENV_DIR" 2>/dev/null \
      || uv venv --no-project --python 3.12 "$VENV_DIR"
  fi

  echo "[2/4] Installing ms-teams package & dependencies via uv ..."
  uv pip install --python "$VENV_DIR/bin/python" --offline "$SCRIPT_DIR" 2>/dev/null \
    || uv pip install --python "$VENV_DIR/bin/python" "$SCRIPT_DIR"
else
  PYTHON_BIN="$PREFERRED_PYTHON"
  if [[ -z "$PYTHON_BIN" ]]; then
    for cand in python3.13 python3.12 python3.11 python3.10 python3; do
      if command -v "$cand" >/dev/null 2>&1; then
        if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
          PYTHON_BIN="$(command -v "$cand")"
          break
        fi
      fi
    done
  fi
  if [[ -z "$PYTHON_BIN" ]]; then
    echo "Error: Python 3.10+ is required (or install uv)." >&2
    exit 1
  fi

  echo "[1/4] Preparing virtualenv at $VENV_DIR using $PYTHON_BIN ..."
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    "$PYTHON_BIN" -m venv "$VENV_DIR"
  fi

  echo "[2/4] Installing ms-teams package & dependencies ..."
  "$VENV_DIR/bin/pip" install --upgrade --quiet "$SCRIPT_DIR" \
    || "$VENV_DIR/bin/pip" install --upgrade --quiet -i https://mirrors.aliyun.com/pypi/simple/ "$SCRIPT_DIR"
fi

echo "[3/4] Linking $VENV_DIR/bin/ms-teams -> $BIN_DIR/ms-teams ..."
ln -sf "$VENV_DIR/bin/ms-teams" "$BIN_DIR/ms-teams"

VERSIONS="$("$VENV_DIR/bin/python" -c 'import sys, cryptography, duckdb, ms_teams; print(f"ms-teams {ms_teams.__version__}, Python {sys.version.split()[0]}, cryptography {cryptography.__version__}, duckdb {duckdb.__version__}")')"
if [[ "${1:-}" != "--no-skill" ]]; then
  echo "[4/4] Syncing embedded SKILL.md -> ~/.agents/skills/ms-teams (+ Claude/Codex symlinks) ..."
  "$BIN_DIR/ms-teams" skill --stub > "$SCRIPT_DIR/SKILL.md"
  "$BIN_DIR/ms-teams" skill install >/dev/null
fi

SINK_DB="${MS_TEAMS_SINK_DB:-${MS_TEAMS_SINK_DIR:-$HOME/.local/state/ms-teams}/sink.db}"
if [[ -f "$SINK_DB" ]]; then
  echo "[post] Checking sink DB schema migrations ($SINK_DB) ..."
  "$BIN_DIR/ms-teams" --output text sink migrate
fi

echo "Done! ($VERSIONS)"
echo "  ms-teams --output text whoami"
echo "  ms-teams --output text inbox"
echo "  ms-teams --output text sink stats"
echo "  ms-teams skill"
