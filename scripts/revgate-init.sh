#!/usr/bin/env bash
# Initialise (ou réinitialise) le gate de review M3 dans REVGATE_DIR.
# Défaut PRIVÉ (durcissement vs upstream, cf. docs/SECURITY-NOTES.md) :
#   ${REVGATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/revgate}  (0700)
# et non plus /tmp/revgate, lisible/inscriptible par les autres utilisateurs locaux.
# Usage :
#   scripts/revgate-init.sh                       # criteria par défaut (démo hello.txt)
#   scripts/revgate-init.sh "critère ligne 1" "critère ligne 2"
#   CRITERIA_FILE=/chemin/criteria.md scripts/revgate-init.sh
#   scripts/revgate-init.sh --allow-fast [...]    # crée AUSSI le marqueur fast-ok
# Effets : écrit criteria.md, supprime review-verdict.json, (re)crée le marqueur
# review-verdict.json.stale → tout verdict plus ancien est refusé par le hook, et
# supprime le marqueur fast-ok (sauf --allow-fast) → VIBE_FAST=1 seul ne bypass plus.
set -euo pipefail

ALLOW_FAST=0
if [ "${1:-}" = "--allow-fast" ]; then
  ALLOW_FAST=1
  shift
fi

GATE_DIR="${REVGATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/revgate}"
mkdir -p "$GATE_DIR"
chmod 700 "$GATE_DIR" 2>/dev/null || echo "revgate-init : ATTENTION : impossible de passer $GATE_DIR à 0700 (le hook le refusera)" >&2

if [ -n "${CRITERIA_FILE:-}" ]; then
  cp "$CRITERIA_FILE" "$GATE_DIR/criteria.md"
elif [ "$#" -gt 0 ]; then
  printf '%s\n' "$@" > "$GATE_DIR/criteria.md"
else
  printf 'le fichier %s/hello.txt existe et contient le mot salut\n' "$GATE_DIR" > "$GATE_DIR/criteria.md"
fi

rm -f "$GATE_DIR/review-verdict.json" "$GATE_DIR/fast-ok"
date -u +%Y-%m-%dT%H:%M:%SZ > "$GATE_DIR/review-verdict.json.stale"
if [ "$ALLOW_FAST" -eq 1 ]; then
  : > "$GATE_DIR/fast-ok"
fi

echo "revgate initialisé dans $GATE_DIR :"
sed 's/^/  - /' "$GATE_DIR/criteria.md"
if [ "$ALLOW_FAST" -eq 1 ]; then
  echo "  (marqueur fast-ok présent : VIBE_FAST=1 pourra court-circuiter le gate)"
else
  echo "  (marqueur fast-ok absent : VIBE_FAST=1 seul est REFUSÉ par le hook)"
fi
