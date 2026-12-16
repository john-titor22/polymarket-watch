#!/bin/sh
# Publishes a read-only snapshot of the /record page to the public portfolio (/srv/pilot/record/).
# Only the scorecard (questions, prices, results) is copied: no wallets, no API, no server port exposed.
# Run hourly by polymarket-record.timer on the home server.
set -eu
OUT=/srv/pilot/record
SRC=/opt/polymarket-intel/web/record.html
mkdir -p "$OUT"
curl -sf --max-time 30 http://127.0.0.1:4370/api/scorecard -o "$OUT/scorecard.json.tmp"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); [d[k] for k in ('rows','groups','rules')]" "$OUT/scorecard.json.tmp"
mv "$OUT/scorecard.json.tmp" "$OUT/scorecard.json"
sed -e 's#fetch("/api/scorecard")#fetch("scorecard.json", {cache: "no-store"})#' \
    -e 's#Data: <a href="/api/scorecard">/api/scorecard</a> · <a href="/">Back to the globe</a>#Snapshot updated hourly · Data: <a href="scorecard.json">scorecard.json</a> · <a href="../">Back to the profile</a>#' \
    "$SRC" > "$OUT/index.html.tmp"
grep -q 'fetch("scorecard.json"' "$OUT/index.html.tmp"
mv "$OUT/index.html.tmp" "$OUT/index.html"
