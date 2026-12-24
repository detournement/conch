#!/usr/bin/env bash
set -euo pipefail

# ─────────────────────────────────────────────────────────────────────────────
# Conch installer
# Adds LLM-assisted shell commands (ask, chat) to your terminal.
# ─────────────────────────────────────────────────────────────────────────────

CYAN='\033[1;36m'
GREEN='\033[1;32m'
YELLOW='\033[1;33m'
RED='\033[1;31m'
DIM='\033[2m'
BOLD='\033[1m'
RST='\033[0m'

CONCH_DIR="$(cd "$(dirname "$0")" && pwd)"

info()  { printf "${CYAN}▸${RST} %s\n" "$*"; }
ok()    { printf "${GREEN}✓${RST} %s\n" "$*"; }
warn()  { printf "${YELLOW}!${RST} %s\n" "$*"; }
err()   { printf "${RED}✗${RST} %s\n" "$*"; }

# ── Checks ───────────────────────────────────────────────────────────────────

printf "\n${BOLD}${CYAN}  🐚 Conch installer${RST}\n"
printf "  ${DIM}LLM-assisted shell — ask, chat, get commands${RST}\n\n"

# Python 3
if ! command -v python3 &>/dev/null; then
    err "Python 3 is required but not found."
    echo "  Install with: brew install python3"
    exit 1
fi
if ! PYTHON_VERSION="$(python3 -I -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}"); sys.exit(sys.version_info < (3,9))')"; then
    err "Python 3.9 or newer is required. Nothing installed."
    exit 1
fi
ok "Python ${PYTHON_VERSION} found"

# Shell
USER_SHELL="$(basename "${SHELL:-/bin/zsh}")"
if [[ "$USER_SHELL" != "zsh" && "$USER_SHELL" != "bash" ]]; then
    warn "Shell is '$USER_SHELL' — Conch works best with zsh or bash."
fi
ok "Shell: ${USER_SHELL}"

# ── Install Python package ───────────────────────────────────────────────────

# Load only this checkout, even if a different conch is already installed.
# Never source .env or pass model keys to a package build.
(
    cd "$CONCH_DIR"
    python3 -I -B -c 'import os,sys; sys.path.insert(0,os.getcwd()); from conch.installation import main; sys.exit(main())' "$@"
)
if [[ $# -gt 0 ]]; then
    exit 0
fi
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/conch"
CONFIG_FILE="$CONFIG_DIR/config"
MCP_FILE="$CONFIG_DIR/mcp.json"
info "Existing provider settings preserved. Run conch setup to sign in or repair access."

# ── Done ─────────────────────────────────────────────────────────────────────

printf "\n${BOLD}${GREEN}  ✓ Conch installed!${RST}\n\n"
printf "  ${BOLD}Open a new terminal${RST}, then:\n\n"
printf "    ${CYAN}conch${RST}              → multi-turn chat with tools\n"
printf "    ${CYAN}conch-ask${RST} list files → inline command generation\n"
if [[ "$USER_SHELL" == zsh ]]; then
    printf "    ${CYAN}Ctrl+G${RST}             → ask for a shell command\n"
    printf "    ${CYAN}Ctrl+X Ctrl+G${RST}      → start chat via shortcut\n"
elif [[ "$USER_SHELL" == bash ]]; then
    printf "    ${CYAN}Ctrl+Space${RST}         → ask for a shell command\n"
fi
printf "\n  ${DIM}Config:  %s${RST}\n" "$CONFIG_FILE"
printf "  ${DIM}API/integration keys: %s/env (managed by conch keys)${RST}\n" "$CONFIG_DIR"
printf "  ${DIM}MCP:     %s${RST}\n" "$MCP_FILE"
printf "  ${DIM}Docs:    README.md → Install and first run; /help inside chat${RST}\n\n"
printf "  ${BOLD}Provider setup:${RST} conch setup verifies access and repairs sign-in.\n"
printf "  Seats use your own subscription through an official CLI (install it first):\n"
printf "    ${CYAN}conch auth login claude-code${RST}  → Claude subscription\n"
printf "    ${CYAN}conch auth login codex${RST}        → ChatGPT subscription\n"
printf "    ${CYAN}conch auth --help${RST}             → CLI installation and setup steps\n"
printf "  API keys are optional, separately billed alternatives; existing settings are kept.\n"
printf "  Local models and optional subagents: docs/LOCAL-SUBAGENTS.md\n\n"
