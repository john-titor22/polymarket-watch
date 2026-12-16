#!/bin/sh
# Publishes a read-only snapshot of the /record page to GitHub Pages (john-titor22/polymarket-record).
# Only the scorecard (questions, prices, results) is copied: no wallets, no API, no server port exposed.
# Run hourly by polymarket-record.timer on the home server.
# Pushes only if the repo's deploy key (~/.ssh/record_deploy, host alias github-record) is set up;
# each push is one orphan commit by a bot identity, so the repo never grows and nothing counts as the owner's activity.
set -eu
WORK="$HOME/record-pages"
SRC=/opt/polymarket-intel/web/record.html
mkdir -p "$WORK"
curl -sf --max-time 30 http://127.0.0.1:4370/api/scorecard -o "$WORK/scorecard.json.tmp"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); [d[k] for k in ('rows','groups','rules')]" "$WORK/scorecard.json.tmp"
mv "$WORK/scorecard.json.tmp" "$WORK/scorecard.json"
sed -e 's#fetch("/api/scorecard")#fetch("scorecard.json", {cache: "no-store"})#' \
    -e 's#Data: <a href="/api/scorecard">/api/scorecard</a> · <a href="/">Back to the globe</a>#Snapshot updated hourly · Data: <a href="scorecard.json">scorecard.json</a> · <a href="https://john-titor22.github.io/">Back to the portfolio</a>#' \
    "$SRC" > "$WORK/index.html.tmp"
grep -q 'fetch("scorecard.json"' "$WORK/index.html.tmp"
mv "$WORK/index.html.tmp" "$WORK/index.html"
touch "$WORK/.nojekyll"
[ -f "$HOME/.ssh/record_deploy" ] || { echo "no deploy key yet: snapshot kept in $WORK, not pushed"; exit 0; }
cd "$WORK"
[ -d .git ] || { git init -q -b main; git remote add origin git@github-record:john-titor22/polymarket-record.git; }
git checkout -q --orphan snap
git add -A
git -c user.name=polymarket-record -c user.email=polymarket-record@users.noreply.github.com commit -qm "Track record snapshot $(date -u +%FT%H:%MZ)"
git push -q -f origin snap:main
git checkout -q -B main snap && git branch -q -D snap
