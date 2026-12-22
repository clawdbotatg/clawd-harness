#!/bin/sh
# checkall — run EVERY guard in this repo: all python tests (root, fleet,
# controller, tools) and every UI probe. Exists because guards were rotting silently (2026-08-29:
# tapprobe red since the 08-26 iron-detail-page removal, tabswitchprobe dead on
# a hardcoded cid — the tap-swallow class of bug shipped again with its guard
# broken and nobody knew). Probes and tests are DISCOVERED, not listed, so a
# new guard is in the gate the day it lands and a renamed one can't fall out.
#
#   tools/checkall.sh > /tmp/c.log     # everything; non-zero exit on any red;
#                                      # the failed list is printed LAST
#
# Excluded by name (debug tools, not guards): uiprobe (screenshot driver),
# tldrgeom (needs a live pid/cid).
# Probes never touch the running harness: tools/pageserver.py serves THIS
# checkout's index.html with made-up sessions on a free port, and every probe
# reads that port from HARNESS_PORT. So a worktree tests its own page.
# A guard that exits 77 could not run its checks: counted as SKIP, not PASS.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
if [ "${1:-}" = --one ]; then   # one guard → "<label> PASS", "SKIP" or "FAIL" + its tail
  f=$2; label=${f#"$ROOT"/}
  case "$f" in *.mjs) out=$(cd "$HERE" && node "$f" 2>&1) ;;
              "$ROOT"/controller/*) m=${label%.py}; out=$(cd "$ROOT" && python3 -m "controller.${m#controller/}" 2>&1) ;;   # package-relative imports
              *) out=$(python3 "$f" 2>&1) ;; esac
  rc=$?
  if [ $rc -eq 0 ]; then echo "$label PASS"
  elif [ $rc -eq 77 ]; then echo "$label SKIP"; echo "$out" | grep SKIP | sed 's/^/    /'
  else echo "$label FAIL"; echo "$out" | tail -6 | sed 's/^/    /'; fi
  exit 0
fi
probes=$(ls "$HERE"/*.mjs | grep -vE '/(uiprobe|tldrgeom)[.]mjs$')
noprobes=""
if [ ! -d "$HERE/node_modules/playwright-core" ]; then
  noprobes="$(echo "$probes" | wc -l | tr -d ' ') UI probes not run: tools/node_modules is missing. Run: cd $HERE && npm install"
  probes=""
else
  portfile=$(mktemp); srv=""
  trap 'kill $srv 2>/dev/null; rm -f "$portfile"' EXIT
  trap 'exit 1' INT TERM HUP
  python3 "$HERE/pageserver.py" > "$portfile" & srv=$!
  i=0; while [ ! -s "$portfile" ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
  HARNESS_PORT=$(cat "$portfile"); export HARNESS_PORT
  [ -n "$HARNESS_PORT" ] || { echo "RED — tools/pageserver.py did not start"; exit 1; }
fi
# Guards run side by side (10-03: one at a time took ~8 min). Each guard's
# output is printed whole, so lines never interleave.
res=$({ ls "$ROOT"/test_*.py "$ROOT"/fleet/test_*.py "$ROOT"/controller/test_*.py "$HERE"/test_*.py
        [ -z "$probes" ] || echo "$probes"
      } | xargs -P "${JOBS:-6}" -n 1 sh "$0" --one)
# A timing probe can flake under parallel load: rerun each failure once, alone.
fails=""
# (only the unindented "<label> FAIL" lines — a guard's own indented tail can end in FAIL too)
for label in $(echo "$res" | sed -n '/^[^ ]/s/ FAIL$//p'); do
  again=$(sh "$0" --one "$ROOT/$label")
  case "$again" in *" PASS") echo "$label flaky (passed on retry)" ;;
                   *) echo "$again"; fails="$fails$label
" ;; esac
done
skips=$(echo "$res" | grep -c '^[^ ].* SKIP$')
[ "$skips" = 0 ] || { echo "SKIPPED — $skips guard(s) could not test:"; echo "$res" | awk '/^[^ ]/ { p = / SKIP$/ } p'; }
[ -z "$noprobes" ] || fails="$fails$noprobes
"
if [ -z "$fails" ]; then
  echo "ALL GREEN ($(echo "$res" | grep -c '^[^ ].* \(PASS\|FAIL\)$') guards, $skips skipped)"; exit 0
fi
echo
printf "RED — failed:\n%s" "$fails"
exit 1
