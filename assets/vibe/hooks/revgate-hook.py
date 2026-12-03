#!/usr/bin/env python3
"""Hook « revgate » — gate de review force (post_agent + post_llm strict).

Contrat vérifié vibe 3.1.4 (mistralai_vibe_local_harness/vibe/_foreign_hooks.py) :
- stdin : JSON {hook_event_name, session_id, transcript_path, cwd,
  parent_session_id, agent_name, turn_id, response_text}
- sortie : exit 0 + stdout JSON {"decision": "allow"|"deny", "reason", "system_message"}.
  decision=deny ⇒ le harness redemande une révision à l'agent (retry, budget 3/turn
  via _MAX_POST_AGENT_RETRIES, puis acceptation forcée).
- PIÈGE : une erreur d'exécution (exit != 0, timeout, stdout invalide) fait ACCEPTER
  le tour ("post_agent — always accepts the turn"). Le fail-closed est donc porté par
  ce script : toute exception interne produit un DENY avec exit 0. Ne jamais
  remonter un exit != 0. `strict=true` est interdit sur post_agent (le loader
  invaliderait le hook entier) mais PERMIS sur post_llm.

Deux évènements, un seul script :
- post_agent (hooks.toml, non strict) : porte la gate principale.
- post_llm (hooks.toml, strict=true) : durcissement anti-contournement — quand le
  budget de retries post_agent est épuisé pour la session (acceptation forcée
  imminente), le verdict est ré-exigé au niveau LLM. Ne bloque JAMAIS le travail en
  cours : hors budget épuisé, post_llm répond allow.

Durcissements sécurité vs upstream (cf. docs/SECURITY-NOTES.md) :
- GATE_DIR privé par défaut : $REVGATE_DIR si posé, sinon
  ${XDG_STATE_HOME:-~/.local/state}/revgate (0700). L'ancien /tmp/revgate reste
  honoré (avec note de migration dans hook.log) uniquement s'il contient des
  criteria actives et si le nouveau dossier n'existe pas.
- Refus (deny) si GATE_DIR est inscriptible au groupe/aux autres (falsification
  possible des verdicts par un autre utilisateur local).
- Lectures anti-symlink (O_NOFOLLOW) : un criteria ou un verdict pointant
  ailleurs est refusé.
- VIBE_FAST=1 ne court-circuite PLUS la gate seul : il exige en plus le marqueur
  fast-ok dans GATE_DIR (créé par scripts/revgate-init.sh --allow-fast), et le
  bypass est journalisé en WARNING.

Deux modes de criteria :
- PAQUET UNIQUE : $REVGATE_DIR/criteria.md + review-verdict.json (comportement M3).
- MULTI-PAQUETS : $REVGATE_DIR/criteria-<slug>.md, un par paquet de plan ;
  chacun exige son verdict review-verdict-<slug>.json, frais et lié par hash.
  La gate n'ouvre que si TOUS les paquets sont approuvés.

Inactif si aucun criteria n'existe (défaut : dossier privé ci-dessus).
"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

FAST_MARKER = "fast-ok"
#: Budget de retries du harness pour post_agent (_MAX_POST_AGENT_RETRIES, vibe
#: 3.1.4) : au-delà, le tour est accepté de force — c'est ce que post_llm couvre.
POST_AGENT_RETRY_BUDGET = 3
_LOG_NAME = "hook.log"


def _default_gate_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME", "").strip() or os.path.expanduser("~/.local/state")
    return Path(state) / "revgate"


def _resolve_gate_dir() -> tuple[Path, str]:
    """(GATE_DIR, note de migration éventuelle). REVGATE_DIR l'emporte toujours."""
    env = os.environ.get("REVGATE_DIR", "").strip()
    if env:
        return Path(env), ""
    private = _default_gate_dir()
    legacy = Path("/tmp/revgate")
    if not private.is_dir() and legacy.is_dir() and any(legacy.glob("criteria*.md")):
        return legacy, (f"migration : criteria actives dans l'ancien défaut {legacy} — "
                        f"déplacez-les vers {private} (chmod 700) pour un gate privé")
    return private, ""


GATE_DIR, _MIGRATION_NOTE = _resolve_gate_dir()
LOG = GATE_DIR / _LOG_NAME

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _log(line: str) -> None:
    try:
        GATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}\n")
    except OSError:
        pass


def _read_bytes_safe(path: Path) -> bytes:
    """Lecture sans suivre les symlinks : un criteria/verdict pointé ailleurs est refusé."""
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def _stat_no_follow(path: Path) -> os.stat_result:
    return os.stat(path, follow_symlinks=False)


def _emit(decision: str, reason: str, note: str = "", session_id: str = "?") -> None:
    """Une seule décision sur stdout, exit 0 toujours (fail-closed par construction)."""
    _log(f"session={session_id} {decision}: {reason[:300]}")
    print(json.dumps(
        {"decision": decision, "reason": reason, "system_message": note or reason},
        ensure_ascii=False,
    ))


def _criteria_lines(path: Path) -> list[str]:
    return [ln.strip() for ln in _read_bytes_safe(path).decode("utf-8").splitlines()
            if ln.strip()]


def _packages() -> list[tuple[Path, Path]]:
    """(criteria, verdict) à satisfaire : mode mono, puis mode multi-paquets."""
    pairs: list[tuple[Path, Path]] = []
    mono = GATE_DIR / "criteria.md"
    if mono.is_file():
        pairs.append((mono, GATE_DIR / "review-verdict.json"))
    for crit in sorted(GATE_DIR.glob("criteria-*.md")):
        slug = crit.name[len("criteria-"):-len(".md")]
        pairs.append((crit, GATE_DIR / f"review-verdict-{slug}.json"))
    return pairs


def _dir_is_private(path: Path) -> bool:
    """False si le dossier du gate est inscriptible au groupe/aux autres (falsifiable)."""
    try:
        mode = _stat_no_follow(path).st_mode
    except OSError:
        return True  # absent : sera créé 0700 par _log/le script d'init
    return (mode & 0o022) == 0


def _fast_ok() -> bool:
    """VIBE_FAST=1 ne suffit plus : le marqueur fast-ok doit exister dans GATE_DIR."""
    try:
        os.close(os.open(GATE_DIR / FAST_MARKER, os.O_RDONLY | _NOFOLLOW))
        return True
    except OSError:
        return False


def _recent_denies(session_id: str) -> int:
    """deny consécutifs de cette session dans hook.log depuis le dernier allow."""
    try:
        text = _read_bytes_safe(LOG).decode("utf-8", "replace")
    except OSError:
        return 0
    tag = f"session={session_id} "
    count = 0
    for line in reversed(text.splitlines()):
        if tag not in line:
            continue
        if " deny:" in line:
            count += 1
        elif " allow:" in line:
            break
    return count


def _deny_reason(crit: Path, verdict: Path, criteria_hash: str) -> str:
    return (
        "GATE REVIEW ACTIVE — ne conclus pas. Le verdict de review est absent, "
        "stale, ou ne couvre pas le critère. Procédure obligatoire : "
        "1) lance le sous-agent reviewer (outil task avec agent=\"reviewer\", ou "
        "agents.spawn type \"reviewer\") avec cette consigne exacte : « Vérifie "
        f"chaque ligne de {crit} contre l'état réel des fichiers ; "
        f"criteria_sha256_literal={criteria_hash} ; réponds UNIQUEMENT avec le "
        "JSON de verdict attendu. » "
        f"2) écris le JSON renvoyé par le reviewer MOT POUR MOT dans {verdict} ; "
        "3) réponds de nouveau. N'écris jamais un verdict toi-même."
    )


def _check_package(crit: Path, verdict: Path) -> str | None:
    """None = paquet approuvé ; sinon la raison du deny (auto-portée)."""
    criteria_hash = hashlib.sha256(_read_bytes_safe(crit)).hexdigest()
    stale = verdict.with_suffix(verdict.suffix + ".stale")
    if not verdict.is_file():
        return _deny_reason(crit, verdict, criteria_hash)
    try:
        if stale.exists():
            if _stat_no_follow(verdict).st_mtime < _stat_no_follow(stale).st_mtime:
                return _deny_reason(crit, verdict, criteria_hash)
        data = json.loads(_read_bytes_safe(verdict).decode("utf-8"))
    except (OSError, ValueError) as exc:
        return _deny_reason(crit, verdict, criteria_hash) + f" [verdict illisible: {exc}]"
    if data.get("criteria_sha256") != criteria_hash:
        return _deny_reason(crit, verdict, criteria_hash) + \
            " [verdict ne porte pas le hash des criteria actuels]"
    if data.get("verdict") != "approved":
        return (
            f"Le reviewer a rendu un verdict 'rejected' pour {crit.name}. "
            "Corrige les points signalés, relance le reviewer, puis réécris le verdict."
        )
    checks = {str(c.get("criterion", "")).strip(): bool(c.get("pass"))
              for c in data.get("checks", []) if isinstance(c, dict)}
    missing = [c for c in _criteria_lines(crit) if c not in checks]
    failed = [c for c, ok in checks.items() if not ok]
    if missing or failed:
        return _deny_reason(crit, verdict, criteria_hash) + (
            f" [criteria non couverts: {missing[:3]}]" if missing else
            f" [checks en échec: {failed[:3]}]"
        )
    return None


def _gate_satisfied(packages: list[tuple[Path, Path]]) -> str | None:
    """None = tous les paquets sont approuvés ; sinon la raison du premier refus."""
    for crit, verdict in packages:
        reason = _check_package(crit, verdict)
        if reason:
            return reason
    return None


def evaluate(payload: dict) -> tuple[str, str]:
    event = str(payload.get("hook_event_name") or "?")
    session_id = str(payload.get("session_id") or "?")
    if _MIGRATION_NOTE:
        _log(f"session={session_id} NOTE {_MIGRATION_NOTE}")
    packages = _packages()

    if os.environ.get("VIBE_FAST") == "1":
        if _fast_ok():
            _log(f"session={session_id} WARNING bypass VIBE_FAST=1 (marqueur {FAST_MARKER} présent)")
            return "allow", f"VIBE_FAST=1 + marqueur {FAST_MARKER} — gate court-circuitée ({event})"
        if packages:
            return "deny", (
                f"VIBE_FAST=1 sans marqueur {FAST_MARKER} dans {GATE_DIR} — escape-hatch "
                "refusé. Créez le marqueur explicitement (scripts/revgate-init.sh --allow-fast) "
                "ou retirez VIBE_FAST et passez la review."
            )
        _log(f"session={session_id} WARNING VIBE_FAST=1 sans marqueur (gate inactive, sans effet)")

    if not packages:
        return "allow", f"gate inactive — aucun criteria dans {GATE_DIR} ({event})"

    if not _dir_is_private(GATE_DIR):
        return "deny", (
            f"GATE_DIR {GATE_DIR} est inscriptible au groupe ou aux autres — les verdicts "
            "y sont falsifiables par un autre utilisateur local. Réduisez le dossier à "
            "0700 (chmod 700) avant de conclure."
        )

    # Durcissement post_llm : après épuisement du budget post_agent (acceptation
    # forcée imminente dans le harness), on ré-exige le verdict au niveau LLM.
    # Hors budget épuisé, post_llm n'interfère jamais avec le travail en cours.
    if event == "post_llm" and _recent_denies(session_id) >= POST_AGENT_RETRY_BUDGET:
        reason = _gate_satisfied(packages)
        if reason:
            return "deny", "[revgate-llm] budget post_agent épuisé, verdict non satisfait — " + reason
        return "allow", f"[revgate-llm] budget post_agent épuisé mais gate satisfaite ({event})"
    if event == "post_llm":
        return "allow", f"[revgate-llm] gate satisfaite ou budget post_agent non épuisé ({event})"

    reason = _gate_satisfied(packages)
    if reason:
        tag = f"[{packages[0][0].name}] " if len(packages) == 1 and packages[0][0].name != "criteria.md" else ""
        return "deny", tag + reason
    return "allow", f"review approuvé et à jour ({len(packages)} paquet(s))"


def main() -> None:
    raw = ""
    try:
        raw = sys.stdin.read()
    except OSError:
        pass
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        decision, reason = evaluate(payload)
    except Exception as exc:  # fail-closed : toute erreur interne ⇒ deny
        decision, reason = "deny", (
            f"[erreur hook: {exc!r}] — ne conclus pas, réessaie la procédure reviewer."
        )
    _emit(decision, reason, note=(
        f"[revgate] session={payload.get('session_id')} cwd={payload.get('cwd')}"
    ), session_id=str(payload.get("session_id") or "?"))


if __name__ == "__main__":
    main()
