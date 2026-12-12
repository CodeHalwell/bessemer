#!/usr/bin/env bash
# Two-machine comparison on Google Cloud.
#
#   gcp.sh up      create the server and client VMs in one zone
#   gcp.sh run     bootstrap both and run the comparison (see run_two_machines.sh)
#   gcp.sh down [RUN_ID]  delete both VMs and the placement policy
#   gcp.sh all     up, run, then down even if the run fails
#
# Needs an authenticated gcloud with a default project (or PROJECT set) and
# the default VPC, whose default-allow-internal rule lets the VMs talk.
#
# Defaults: the server is a c3-standard-16 with SMT off (8 physical cores, so
# configs go up to 8-core); the client is a c3-highcpu-44 so the load
# generator has several times the server's cores. Both sit in one compact
# placement group. Roughly US$3/hour together on demand; a default run takes
# about 45 minutes including the build.
set -euo pipefail

ZONE=${ZONE:-europe-west2-a}
PROJECT=${PROJECT:-$(gcloud config get-value project 2>/dev/null)}
PREFIX=${PREFIX:-bessemer-bench}
SERVER_TYPE=${SERVER_TYPE:-c3-standard-16}
CLIENT_TYPE=${CLIENT_TYPE:-c3-highcpu-44}
SERVER_THREADS_PER_CORE=${SERVER_THREADS_PER_CORE:-1}
CONFIGS=${CONFIGS:-1-core,2-core,4-core,8-core}
CONNECTIONS=${CONNECTIONS:-256}
OUT_DIR=${OUT_DIR:-$(git rev-parse --show-toplevel)/benchmarks/results/$(date -u +%F)/compare-two-machine}
region=${ZONE%-*}
server=$PREFIX-server
client=$PREFIX-client
policy=$PREFIX-placement
created_server=false
created_client=false
created_policy=false
run_id=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
gc() { gcloud --project "$PROJECT" "$@"; }

up() {
  if ! gc compute resource-policies describe "$policy" --region "$region" >/dev/null 2>&1; then
    gc compute resource-policies create group-placement "$policy" \
      --region "$region" --collocation collocated --description "bessemer-bench-$run_id"
    created_policy=true
  fi
  common=(--zone "$ZONE" --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud
    --boot-disk-size 50GB --boot-disk-type pd-balanced --resource-policies "$policy"
    --maintenance-policy TERMINATE --labels "purpose=bessemer-bench,run=$run_id")
  gc compute instances create "$server" "${common[@]}" --machine-type "$SERVER_TYPE" \
    --threads-per-core "$SERVER_THREADS_PER_CORE"
  created_server=true
  gc compute instances create "$client" "${common[@]}" --machine-type "$CLIENT_TYPE"
  created_client=true
  echo "waiting for SSH"
  for host in "$server" "$client"; do
    for _ in $(seq 30); do
      gc compute ssh "$host" --zone "$ZONE" --quiet --command true >/dev/null 2>&1 && break
      sleep 10
    done
  done
}

run() {
  server_ip=$(gc compute instances describe "$server" --zone "$ZONE" \
    --format 'value(networkInterfaces[0].networkIP)')
  CLOUDSDK_CORE_PROJECT=$PROJECT TRANSPORT=gcloud ZONE=$ZONE \
    "$(dirname "$0")/run_two_machines.sh" "$server" "$client" "$server_ip" "$OUT_DIR" \
    --configs "$CONFIGS" --connections "$CONNECTIONS" "$@"
}

retry_policy() {
  local wanted=$1 entry actual description
  entry=$(gc compute resource-policies list --filter="name=$policy AND region:($region)" \
    --format='value(name,description)') || return 1
  [[ -n $entry ]] || return 0
  IFS=$'\t' read -r actual description <<< "$entry"
  if [[ $entry == *$'\n'* || $actual != "$policy" ]]; then
    echo "refusing cleanup: unexpected placement policy inventory" >&2
    return 1
  fi
  if [[ ! $description =~ ^bessemer-bench-([0-9a-f]{32})$ ]]; then
    [[ -z $wanted ]] && return 0
    echo "refusing cleanup: cannot establish ownership of $policy" >&2
    return 1
  fi
  local owner=${BASH_REMATCH[1]}
  if [[ -z $wanted ]]; then
    echo "no VMs remain; verify the owner of $policy and retry: gcp.sh down $owner" >&2
    return 1
  fi
  if [[ $wanted != "$owner" ]]; then
    echo "refusing cleanup: run ID does not match $policy" >&2
    return 1
  fi
  run_id=$wanted
  delete_policy retry
}

down() {
  local wanted=${1-} name owner entry actual purpose found=
  if (( $# > 1 )) || [[ -n $wanted && ! $wanted =~ ^[0-9a-f]{32}$ ]]; then
    echo "usage: gcp.sh down [RUN_ID]" >&2
    return 2
  fi
  for name in "$server" "$client"; do
    entry=$(gc compute instances list --zones "$ZONE" \
      --filter="name=$name" --format='value(name,labels.purpose,labels.run)') || return 1
    [[ -n $entry ]] || continue
    IFS=$'\t' read -r actual purpose owner <<< "$entry"
    if [[ $actual != "$name" || $purpose != bessemer-bench || ! $owner =~ ^[0-9a-f]{32}$ ||
          ( -n $found && $owner != "$found" ) || ( -n $wanted && $owner != "$wanted" ) ]]; then
      echo "refusing cleanup: cannot establish ownership of $name" >&2
      return 1
    fi
    found=$owner
    if [[ $name == "$server" ]]; then created_server=true; else created_client=true; fi
  done
  if [[ -z $found ]]; then
    retry_policy "$wanted"
    return
  fi
  run_id=$found
  created_policy=true
  cleanup_run
}

delete_policy() {
  local owner
  owner=$(gc compute resource-policies describe "$policy" --region "$region" --format='value(description)') || return 1
  if [[ $owner == "bessemer-bench-$run_id" ]]; then
    gc compute resource-policies delete "$policy" --region "$region" --quiet
  elif [[ ${1-} == retry ]]; then
    echo "refusing cleanup: ownership changed for $policy" >&2
    return 1
  fi
}

cleanup_run() {
  local name owner failed=0
  for name in "$server" "$client"; do
    if [[ $name == "$server" && $created_server == false ]] ||
       [[ $name == "$client" && $created_client == false ]]; then continue; fi
    owner=$(gc compute instances describe "$name" --zone "$ZONE" --format='value(labels.run)') || { failed=1; continue; }
    if [[ $owner == "$run_id" ]]; then
      gc compute instances delete "$name" --zone "$ZONE" --quiet || failed=1
    fi
  done
  if $created_policy; then
    delete_policy || failed=1
  fi
  return "$failed"
}

action=${1:-}
shift || true
case "$action" in
  up) trap 'cleanup_run || exit 1' EXIT; up; trap - EXIT ;;
  run) run "$@" ;;
  down) down "$@" ;;
  all)
    trap 'cleanup_run || exit 1' EXIT
    up
    run "$@"
    ;;
  *)
    echo "usage: gcp.sh up|run|down|all [run_compare args]" >&2
    exit 2
    ;;
esac
