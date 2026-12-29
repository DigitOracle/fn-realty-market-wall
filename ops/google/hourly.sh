#!/usr/bin/env bash
# At 09:20, 11:20, 13:20, 15:20 and 17:20 Dubai, on the Google Cloud machine: ask DLD for the newest deals and push them to the branch "hourly".
# The push starts "Refresh wall" on GitHub (see .github/workflows/refresh-wall.yml), which puts them on main with everything else.
# Never push to main from here: Vercel bills each publish, and every commit to main is one.
# When DLD does not answer, the refresh is started all the same and the wall keeps its last deals file.
# Installed by install.sh as /opt/fn-wall/bin/hourly.sh; log: journalctl -u fn-wall
set -uo pipefail
HOME_DIR=/opt/fn-wall
export GIT_SSH_COMMAND="ssh -i $HOME_DIR/key/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=$HOME_DIR/key/known_hosts -o StrictHostKeyChecking=yes -o ConnectTimeout=20"
cd "$HOME_DIR/repo" || exit 1

latest() {
  for k in 1 2 3 4; do
    timeout 60 git fetch -q --depth 1 origin main && git reset -q --hard origin/main && return 0
    sleep $((k * 10))
  done
  echo "GitHub did not answer"; return 1
}

latest || exit 1
new=$(mktemp)
if out=$(timeout 220 "$HOME_DIR/venv/bin/python" -I pipeline/live_deals.py 2>&1); then
  deals=ok; cp public/data/deals.json "$new"
else
  deals=failed
fi
echo "${out##*$'\n'}"

for k in 1 2 3 4; do
  latest || exit 1
  [ "$deals" = ok ] && cp "$new" public/data/deals.json
  printf '{"at": "%s", "deals": "%s"}\n' "$(TZ=Asia/Dubai date '+%Y-%m-%dT%H:%M:%S+04:00')" "$deals" > pipeline/state/hourly.json
  git add public/data/deals.json pipeline/state/hourly.json 2>/dev/null || git add pipeline/state/hourly.json
  git commit -q -m "Start $(TZ=Asia/Dubai date '+%d %b %H:%M') Dubai, DLD deals $deals" || exit 1
  if timeout 60 git push -q --force origin HEAD:refs/heads/hourly; then
    echo "pushed, DLD deals $deals"
    [ "$deals" = ok ]; exit
  fi
  sleep $((k * 5))                      # GitHub did not take it: try again
done
echo "could not push"; exit 1
