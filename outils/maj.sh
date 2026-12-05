#!/bin/bash
# Mise à jour du serveur depuis GitHub, en une commande (en root, depuis n'importe quel dossier) :
#
#   /git/StickScans/outils/maj.sh              déploie la dernière version de la branche main sur GitHub
#   /git/StickScans/outils/maj.sh abc1234      déploie ce commit (ou ce tag) précis, s'il est sur GitHub
#   /git/StickScans/outils/maj.sh --sans-ci    sans attendre GitHub : les tests sont alors lancés ici
#
# Le code ne s'écrit plus sur le serveur : il est modifié ailleurs (branche, pull request, tests GitHub), puis fusionné
# dans main. Ce script ne fait que le récupérer. Le serveur n'a donc besoin d'AUCUN droit d'écriture sur GitHub.
#
# Étapes : récupération de GitHub -> la version doit avoir passé les tests GitHub (attente s'ils tournent encore) ->
# dépendances -> déploiement -> redémarrage -> vérification que chaque instance répond. Si les tests GitHub ont
# échoué, rien n'est déployé. Si une instance ne répond pas, la commande pour revenir en arrière est affichée.
set -euo pipefail

REPO=${STICKSCANS_REPO:-/git/StickScans}
ROOT=${STICKSCANS_ROOT:-/opt/stickscans}
ETC=${STICKSCANS_ETC:-/etc}
VENV=${STICKSCANS_VENV:-$ROOT/venv}
SYSTEMCTL=${STICKSCANS_SYSTEMCTL:-systemctl}
BRANCH=${STICKSCANS_BRANCH:-main}
GITHUB_API=${STICKSCANS_GITHUB_API:-https://api.github.com}
CI_WAIT_MINUTES=${STICKSCANS_CI_WAIT_MINUTES:-20}

die() { echo "ÉCHEC : $*" >&2; exit 1; }
step() { echo; echo "== $*"; }

CHECK_CI=1
REV=""
for arg in "$@"; do
  case "$arg" in
    --sans-ci) CHECK_CI=0 ;;
    *.zip) die "les zips ne sont plus acceptés : pousse les changements sur GitHub, puis relance maj.sh" ;;
    -*) die "option inconnue : $arg" ;;
    *) [ -z "$REV" ] || die "une seule version à la fois"; REV=$arg ;;
  esac
done

cd "$REPO"

step "Récupération depuis GitHub"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  git status --short --untracked-files=no
  die "des fichiers du dépôt ont été modifiés sur le serveur. Les changements se font sur GitHub maintenant.
Pour les abandonner : cd $REPO && git checkout -- ."
fi
git fetch --quiet --prune --tags origin
current_branch=$(git symbolic-ref --quiet --short HEAD || true)
[ "$current_branch" = "$BRANCH" ] || die "le dépôt du serveur doit être sur la branche $BRANCH (il est sur « ${current_branch:-aucune} »)"
if ! git merge-base --is-ancestor HEAD "origin/$BRANCH"; then
  git log --oneline "origin/$BRANCH..HEAD"
  die "ces commits n'existent que sur le serveur (jamais envoyés sur GitHub). Envoie-les depuis ton PC ou
abandonne-les : cd $REPO && git reset --hard origin/$BRANCH"
fi
git merge --quiet --ff-only "origin/$BRANCH"

commit=$(git rev-parse --verify --quiet "${REV:-HEAD}^{commit}") || die "version inconnue : $REV"
short=$(git rev-parse --short "$commit")
if [ -n "$REV" ] && ! git merge-base --is-ancestor "$commit" "origin/$BRANCH"; then
  git branch -r --contains "$commit" | grep -q . || die "$short n'est sur aucune branche de GitHub"
  echo "Attention : $short n'est pas (encore) dans $BRANCH."
fi
echo "Version visée : $(git log -1 --format='%h %s' "$commit")"

# Tests GitHub du commit (.github/workflows/tests.yml) : il faut qu'ils aient tous réussi. Le dépôt est public :
# aucune connexion à GitHub n'est nécessaire (API limitée à 60 appels par heure, largement assez).
ci_state() {
  local repo url json
  url=$(git remote get-url origin)
  repo=${STICKSCANS_GITHUB_REPO:-$(printf '%s' "$url" | sed -E 's#^.*github\.com[:/]##; s#\.git$##; s#/$##')}
  json=$(curl -fsS -H "Accept: application/vnd.github+json" "$GITHUB_API/repos/$repo/commits/$1/check-runs?per_page=100") \
    || { echo "injoignable"; return; }
  printf '%s' "$json" | "$VENV/bin/python" -c '
import json, sys
runs = json.load(sys.stdin).get("check_runs") or []
if not runs:
    print("absents")
elif any(r.get("status") != "completed" for r in runs):
    print("en cours")
elif all(r.get("conclusion") in ("success", "skipped", "neutral") for r in runs):
    print("ok")
else:
    print("échec : " + ", ".join(r.get("name", "?") for r in runs
                                 if r.get("conclusion") not in ("success", "skipped", "neutral")))
'
}

if [ $CHECK_CI = 1 ]; then
  step "Tests GitHub"
  deadline=$(( $(date +%s) + CI_WAIT_MINUTES * 60 ))
  while :; do
    state=$(ci_state "$commit")
    case "$state" in
      ok) echo "Tests GitHub réussis pour $short"; break ;;
      "en cours"|absents)
        [ "$(date +%s)" -lt "$deadline" ] || die "tests GitHub toujours « $state » après $CI_WAIT_MINUTES min : rien n'a été déployé"
        echo "Tests GitHub $state, nouvel essai dans 30 s…"
        sleep 30 ;;
      injoignable) die "GitHub injoignable : rien n'a été déployé (ou relance avec --sans-ci pour tester ici)" ;;
      *) die "tests GitHub en $state : rien n'a été déployé" ;;
    esac
  done
fi

step "Dépendances"
reqs=$(mktemp)
trap 'rm -f "$reqs"' EXIT
git show "$commit:requirements.txt" > "$reqs"
"$VENV/bin/pip" install -q -r "$reqs"

if [ $CHECK_CI = 0 ]; then
  step "Tests (ici, faute de tests GitHub)"
  [ "$commit" = "$(git rev-parse HEAD)" ] || die "--sans-ci ne sert qu'à déployer la dernière version de $BRANCH"
  "$VENV/bin/pip" install -q -r requirements-dev.txt
  "$VENV/bin/python" -m pytest -q --ignore=tests/e2e || die "tests en échec : rien n'a été déployé"
fi

previous=$(cut -d'|' -f1 "$(ls "$ROOT"/*/VERSION 2>/dev/null | head -n 1)" 2>/dev/null || true)

step "Déploiement"
bash "$REPO/outils/deploy.sh" "$commit"

step "Redémarrage"
instances=()
for env in "$ETC"/stickscans-*.env; do
  [ -e "$env" ] || continue
  name=${env#"$ETC"/stickscans-}
  instances+=("${name%.env}")
done
units=()
for name in "${instances[@]}"; do units+=("stickscans@$name"); done
"$SYSTEMCTL" restart "${units[@]}"

step "Vérification"
failed=0
for name in "${instances[@]}"; do
  port=$(sed -n 's/^PORT=//p' "$ETC/stickscans-$name.env" | tr -d '"'"'"' \r' | head -n 1)
  ok=0
  for _ in $(seq 1 30); do
    if curl -fsS -o /dev/null "http://127.0.0.1:$port/api/auth/status" 2>/dev/null; then ok=1; break; fi
    sleep 1
  done
  if [ $ok = 1 ]; then
    echo "stickscans@$name (port $port) : OK"
  else
    echo "stickscans@$name (port $port) : NE RÉPOND PAS — journalctl -u stickscans@$name -n 50 --no-pager"
    failed=1
  fi
done

if [ $failed = 1 ]; then
  [ -n "$previous" ] && echo "Pour revenir à la version précédente : bash $REPO/outils/deploy.sh $previous && systemctl restart ${units[*]}"
  exit 1
fi
echo
echo "Mise à jour terminée : $(git log -1 --format='%h %s' "$commit")"
