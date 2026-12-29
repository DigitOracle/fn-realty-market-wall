#!/usr/bin/env bash
# Run with sudo on the Google Cloud machine, from a folder holding this file, hourly.sh, fn-wall.service and fn-wall.timer.
# First run: makes the user, the folders and an SSH key, and prints the public half, to be added to the GitHub repository as a deploy
# key with write access. Second run: copies the repository and installs the timer. It is started by hand (see README.md).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); D=/opt/fn-wall; REPO=git@github.com:DigitOracle/fn-realty-market-wall.git
id fnwall >/dev/null 2>&1 || useradd --system --home-dir $D --shell /usr/sbin/nologin fnwall
install -d -o root -g root -m 755 $D $D/bin
install -d -o fnwall -g fnwall -m 700 $D/key
install -o root -g root -m 755 "$here/hourly.sh" $D/bin/hourly.sh
[ -f $D/key/id_ed25519 ] || runuser -u fnwall -- env HOME=$D ssh-keygen -q -t ed25519 -N "" -C "fn-wall on the Google machine" -f $D/key/id_ed25519
echo "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" > $D/key/known_hosts
chown fnwall:fnwall $D/key/known_hosts
if [ ! -x $D/venv/bin/python ]; then
  install -d -o fnwall -g fnwall $D/venv
  runuser -u fnwall -- env HOME=$D python3 -m venv $D/venv
  runuser -u fnwall -- env HOME=$D $D/venv/bin/pip install -q --no-cache-dir --disable-pip-version-check "duckdb>=1.1" requests
fi
G="ssh -i $D/key/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=$D/key/known_hosts -o StrictHostKeyChecking=yes"
if [ ! -d $D/repo/.git ]; then
  install -d -o fnwall -g fnwall $D/repo
  if ! runuser -u fnwall -- env HOME=$D GIT_SSH_COMMAND="$G" git clone -q --depth 1 --branch main $REPO $D/repo; then
    echo "NOT DONE YET: add this key to the repository, then run this again:"; cat $D/key/id_ed25519.pub; exit 0
  fi
fi
runuser -u fnwall -- env HOME=$D git -C $D/repo config user.name "market-wall-bot"
runuser -u fnwall -- env HOME=$D git -C $D/repo config user.email "market-wall-bot@users.noreply.github.com"
on=$(systemctl is-enabled fn-wall.timer 2>/dev/null || true)
[ "$on" != enabled ] || systemctl stop fn-wall.timer      # daemon-reload on a running timer starts a check, and a publish, when a new time has already passed today
install -o root -g root -m 644 "$here/fn-wall.service" "$here/fn-wall.timer" /etc/systemd/system/
systemctl daemon-reload
if [ "$on" = enabled ]; then                              # take over changed times, counting from now
  touch /var/lib/systemd/timers/stamp-fn-wall.timer
  systemctl start fn-wall.timer
fi
echo "INSTALLED"
