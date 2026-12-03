#!/usr/bin/env bash
# Bad firmware updates on the lab, to see what the rollout does with them: the pipeline for real, to the build the lab
# doesn't run, with faults injected where real ones would show (temporal_client_cli.py start --fault [HOST=]KIND).
# The script approves each stage as a person would, then checks how each host ended, from the pipeline's report.
# lab/policy.yaml plans a canary (127.1.0.1), then waves of 3, then 6.
#
#   silent-fail   The BMC takes the image and reports Completed, but the firmware doesn't change: it got the running
#                 version's package as the target's. Post-check fails, the rollback reinstalls the version before.
#   unhealthy     The new firmware flashes and boots, then fails the post-check: a fault injected where a health
#                 regression would show. The rollback reflashes the version before.
#   rejected      The BMC refuses the image: the payload is cut to 8 MiB on its way. The update fails before any reset,
#                 so the old firmware still runs and there's nothing to roll back.
#   bad-checksum  The image file doesn't match the catalog's sha256: pre-flight blocks every host, none is touched.
#   no-return     The BMC isn't back within the reset timeout (45 s here; a boot takes about 3 min). The rollback
#                 can't bring it back either: its push finds the BMC still booting, so nothing is verified:
#                 needs_attention, left for a person. The BMC comes back later on the new build, unverified.
#   success       A good update, the control: no fault. Every gate passes and every host is updated, the fleet on
#                 the build it didn't run.
#   hybrid        Good and bad updates in one rollout: the canary passes its soak, then wave 1 has a good host and two
#                 bad ones (bmc3 unhealthy, bmc4 rejected). Wave 1 is strict, so any failure halts: wave 2 (6 BMCs)
#                 never starts, and the fleet is left on two builds for a person to look at.
#
#   make fault SCENARIO=<name>
set -euo pipefail
cd "$(dirname "$0")/.."
export SITE=lab
# How each host should end: canary is the plan's canary; untouched, never reached by the run
declare -A expect=(
  [silent-fail]="canary=rolled_back" [unhealthy]="canary=rolled_back" [rejected]="canary=failed"
  [bad-checksum]="canary=blocked" [no-return]="canary=needs_attention"
  [success]="127.1.0.1=updated 127.1.0.2=updated 127.1.0.3=updated 127.1.0.4=updated 127.1.0.5=updated
             127.1.0.6=updated 127.1.0.7=updated 127.1.0.8=updated 127.1.0.9=updated 127.1.0.10=updated"
  [hybrid]="127.1.0.1=updated 127.1.0.2=updated 127.1.0.3=rolled_back 127.1.0.4=failed
            127.1.0.5=untouched 127.1.0.6=untouched 127.1.0.7=untouched 127.1.0.8=untouched
            127.1.0.9=untouched 127.1.0.10=untouched")
declare -A faults=(
  [silent-fail]="--fault silent-fail" [unhealthy]="--fault unhealthy" [rejected]="--fault rejected"
  [no-return]="--fault no-return" [bad-checksum]="" [success]=""
  [hybrid]="--fault 127.1.0.3=unhealthy --fault 127.1.0.4=rejected")
scenario=${1:-none}
[ -n "${expect[$scenario]:-}" ] || { sed -n '2,/^#   make/p' "$0" | cut -c3-; exit 2; }  # the scenarios above
shift
: "${LAB_USERNAME:?the lab login: run it through make fault}" "${LAB_PASSWORD:?}"
bmc=127.1.0.1  # every lab BMC runs the same build between scenarios: this one tells which
py=${PY:-venv/bin/python}

# What the lab runs now, and the catalog's other version: the target
get() { curl -sfk -m 30 -u "$LAB_USERNAME:$LAB_PASSWORD" "https://$bmc$1"; }
manager=$(get /redfish/v1/Managers |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["Members"][0]["@odata.id"])')
running=$(get "$manager" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("FirmwareVersion") or "")')
versions=$(sed -n 's/^    "\([^"]*\)": {file: .*/\1/p' control/catalog/lab/images.yaml)
grep -qxF "$running" <<< "$versions" || { echo "$bmc runs '$running', which control/catalog/lab/images.yaml doesn't list" >&2; exit 1; }
target=$(grep -vxF "$running" <<< "$versions")

# The target approved, and for bad-checksum a catalog whose sha256 for it is wrong
mkdir -p lab/scenario
catalog=control/catalog/lab/images.yaml
cat > lab/scenario/baseline.yaml <<EOF
# Written by lab/scenario.sh for $scenario: the target of the bad update
"- -":
  "Manager (BMC)": "$target"
EOF
if [ "$scenario" = bad-checksum ]; then
  catalog=lab/scenario/images.yaml
  sed "/\"$target\":/s/sha256: \"[0-9a-f]*\"/sha256: \"$(printf '0%.0s' {1..64})\"/" control/catalog/lab/images.yaml > "$catalog"
fi

printf '\n━━━ scenario %s: %s → %s%s ━━━\n' "$scenario" "$running" "$target" \
  "${faults[$scenario]:+ · ${faults[$scenario]}}"
# The pipeline: started, then each stage approved once it waits for it, until it ends
pipeline=pipeline-$(date -u +%Y%m%dT%H%M%SZ)
report=lab/scenario/$pipeline.json
result() { "$py" temporal_client_cli.py report --pipeline "$pipeline" --save "$report" > /dev/null &&
           python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["result"])' "$report"; }
status=0
# shellcheck disable=SC2086
"$py" temporal_client_cli.py start "Manager (BMC)" --pipeline "$pipeline" --scenario "$scenario" \
  --baseline lab/scenario/baseline.yaml --images "$catalog" ${faults[$scenario]} "$@" || status=$?
while [ "$status" -eq 0 ] && [ "$(result)" = "awaiting approval" ]; do
  "$py" temporal_client_cli.py approve --pipeline "$pipeline" || status=$?
done
result > /dev/null

# How each host ended, from the report: in its wave, or left out by the plan; untouched when the run never reached it
canary=$(python3 -c 'import json, sys
w = [d for w in json.load(open(sys.argv[1]))["waves"] if w["name"] == "canary" for d in w["hosts"]]
print(w[0]["host"] if w else "-")' "$report")
ended() {
  python3 -c 'import json, sys
doc = json.load(open(sys.argv[1]))
hosts = {d["host"]: d["state"] for d in [*(d for w in doc["waves"] for d in w["hosts"]), *doc["left_out"]]}
print(hosts.get(sys.argv[2]) or ("blocked" if doc["result"] == "blocked" else "untouched"))' "$report" "$1"
}
# a bad update stops the pipeline at a gate, exit 1; success runs it to its end, exit 0
if [ "$scenario" = success ]; then ok=$([ "$status" -eq 0 ] && echo yes || echo no)
else ok=$([ "$status" -ne 0 ] && echo yes || echo no); fi
printf '\n'
for pair in ${expect[$scenario]}; do
  host=${pair%=*} want=${pair#*=}
  [ "$host" = canary ] && host=${canary/#-/no canary, the plan}
  got=$(ended "$host")
  [ "$got" = "$want" ] && mark=✓ || { mark=✗; ok=no; }
  printf '%s %s: %s (expected %s)\n' "$mark" "$host" "$got" "$want"
done
# The BMCs that refused an image
for pair in ${faults[$scenario]//--fault /}; do
  case $pair in
    rejected) port=${canary##*:} ;;
    *=rejected) port=${pair%=*}; port=${port##*:} ;;
    *) continue ;;
  esac
  echo "bmc${port: -1} keeps the aborted task until it restarts, and pre-flight blocks it until then:" \
    "docker compose -f lab/docker-compose.yaml restart bmc${port: -1}"
done
# A host left for a person keeps its lock in the state database: the next pipeline that needs it stops
[ "$scenario" = no-return ] && echo "$canary keeps its lock, left for a person: make unlock HOST=$canary once it answers"
if [ "$ok" = yes ]; then
  printf '✓ scenario %s: every host ended as expected and the pipeline %s (exit %s): %s\n' "$scenario" \
    "$([ "$scenario" = success ] && echo 'passed every gate' || echo 'stopped at its gate')" "$status" "$pipeline"
else
  printf '✗ scenario %s: not as expected (pipeline exit %s)\n' "$scenario" "$status"
  exit 1
fi
