# Notes de sécurité — durcissements vs upstream (0.3.0)

Cette version applique des durcissements de sécurité identifiés lors d'un audit du
dépôt upstream `MorezMartin/hermes-vibe-acp` (0.2.0). Comportement inchangé pour un
usage single-user sain ; les vecteurs de contournement locaux sont fermés.

## 1. Dossier du gate hors de /tmp (anti-falsification locale)

- **Upstream** : `REVGATE_DIR` par défaut `/tmp/revgate`, généralement `0755` :
  tout utilisateur local pouvait y écrire des verdicts/criteria falsifiés (ou
  poser des symlinks).
- **0.3.0** : défaut privé `${XDG_STATE_HOME:-~/.local/state}/revgate`, créé
  `0700`. `scripts/revgate-init.sh` force `chmod 700`.
- Le hook **refuse (deny)** si `GATE_DIR` est inscriptible au groupe ou aux autres.
- Lectures anti-symlink (`O_NOFOLLOW`) pour criteria, verdicts et hook.log : un
  fichier pointé ailleurs est refusé.
- **Migration** : si `/tmp/revgate` existant contient des criteria actives et que
  le nouveau dossier n'existe pas, le gate continue sur l'ancien chemin (note de
  migration dans `hook.log`). Sinon, déplacez :
  `mkdir -p ~/.local/state && mv /tmp/revgate ~/.local/state/revgate && chmod -R go-rwx ~/.local/state/revgate`
  ou épinglez un chemin explicite avec `REVGATE_DIR`.

## 2. VIBE_FAST ne bypass plus seul

- **Upstream** : `VIBE_FAST=1` dans l'environnement court-circuitait
  silencieusement la gate de review.
- **0.3.0** : `VIBE_FAST=1` exige EN PLUS le marqueur `fast-ok` dans `GATE_DIR`,
  créé explicitement par `scripts/revgate-init.sh --allow-fast` (et supprimé à
  chaque ré-armement du gate). Sans marqueur, un gate armé répond **deny** ;
  avec marqueur, le bypass est journalisé en `WARNING` dans `hook.log`.

## 3. Conclusion forcée couverte par un hook post_llm strict

- **Upstream** : le harness vibe 3.1.4 force l'acceptation d'un tour après
  `_MAX_POST_AGENT_RETRIES` (3) denies `post_agent` — un agent non coopératif
  pouvait attendre ce budget pour conclure sans verdict.
- **0.3.0** : nouveau hook `revgate-llm` (`post_llm`, `match="main"`,
  `strict=true` — autorisé par le loader sur ce type). Il ne bloque QUE si le
  budget post_agent est épuisé pour la session (compté depuis `hook.log`) ET que
  le verdict n'est pas satisfait ; sinon il répond `allow` et n'interfère jamais
  avec le travail en cours.

## 4. default_approval_policy = smart-approve (plus auto-approve)

- **Upstream** : la config vibe installée mettait `auto-approve` par défaut :
  l'agent exécutait tout sans distinction.
- **0.3.0** : `smart-approve`. En headless, une demande d'approbation remonte au
  client Hermes, qui répond `cancelled` par défaut (`VIBE_ACP_APPROVAL=cancel`)
  — les opérations risquées sont refusées proprement, jamais de hang.

## 5. Contrôle du binaire résolu via PATH

- `scripts/bootstrap.sh` affiche le chemin résolu de `vibe-acp`, **échoue** s'il
  est inscriptible par le groupe/les autres, et **avertit** s'il n'appartient pas
  à l'utilisateur courant.
- Le plugin (`__init__.py`) journalise un avertissement quand la commande n'est
  pas un chemin absolu : épinglez avec `VIBE_ACP_BIN` ou
  `HERMES_VIBE_ACP_COMMAND` pour éliminer toute substitution par PATH.

## 6. Échappement sed des placeholders

- `scripts/install-vibe-config.sh` échappe désormais `\`, `&` et `|` dans les
  valeurs d'env avant substitution : un chemin ou id de modèle contenant ces
  caractères ne corrompt plus la config installée (validée TOML après coup,
  comme avant).

## Limites inchangées (documentées upstream, hors périmètre de ce correctif)

- Le verdict reste écrit par l'agent parent (contrôle procédural, pas
  cryptographique) — cf. docs/REVIEW-GATE.md.
- `VIBE_ACP_APPROVAL=allow` reste disponible : la sécurité des approbations
  repose alors sur la politique de l'opérateur.
- Les durcissements protègent contre un attaquant local non-root et contre des
  contournements par l'agent ; ils ne protègent pas d'un root ou d'un
  environnement compromis au niveau du process.
