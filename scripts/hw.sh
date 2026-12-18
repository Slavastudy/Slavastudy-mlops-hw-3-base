#!/usr/bin/env bash
# Git Bash / Linux. No source .env: Docker Compose handles it without echoing credentials.
set -eo pipefail
cd "$(dirname "$0")/.."
[ -n "$CONFIG" ] || CONFIG=baseline
[ -n "$CONCURRENCY" ] || CONCURRENCY=4
[ -n "$EXPERIMENT" ] || EXPERIMENT=hw3
case "$CONFIG" in baseline|candidate) ;; *) echo "CONFIG must be baseline or candidate"; exit 2;; esac
REVISION=$(git rev-parse --short HEAD 2>/dev/null || printf working-tree)
if [ "$(uname -s)" = Linux ]; then
  export HOST_UID=$(id -u)
  export HOST_GID=$(id -g)
fi
normal() {
  AGENT_CONFIG="$CONFIG" CODE_REVISION="$REVISION" MSYS_NO_PATHCONV=1 \
    docker compose --project-name nimbus-hw3 --file compose.yaml "$@"
}
evaluation() {
  AGENT_CONFIG="$CONFIG" CODE_REVISION="$REVISION" ENABLE_TEST_HOOKS=true \
    APP_PORT=18080 JAEGER_PORT=16687 MSYS_NO_PATHCONV=1 \
    docker compose --project-name nimbus-hw3-eval --file compose.yaml "$@"
}
testing() {
  MSYS_NO_PATHCONV=1 docker compose --env-file configs/test.env \
    --project-name nimbus-hw3-test --file compose.test.yaml "$@"
}
command=$1
[ -n "$command" ] || command=help
if [ "$#" -gt 0 ]; then shift; fi
case "$command" in
  up) normal up --build --detach --wait ;;
  health|smoke|seed|chat|confirm|memory) normal run --rm runner "$command" "$@" ;;
  down) normal down ;;
  test)
    testing build
    trap 'testing down --volumes --remove-orphans' EXIT
    testing up --detach postgres migrate fake domain jaeger app
    testing run --rm tests
    ;;
  dev)
    evaluation up --build --detach --wait
    evaluation run --rm runner seed
    evaluation run --rm runner eval --split dev --repeats 1 "$@"
    ;;
  freeze) normal run --rm runner freeze --name "$EXPERIMENT" ;;
  eval)
    evaluation up --build --detach --wait
    evaluation run --rm runner seed
    evaluation run --rm runner eval --split eval --repeats 2 --experiment "$EXPERIMENT" "$@"
    ;;
  load)
    evaluation up --build --detach --wait
    evaluation run --rm runner seed
    evaluation run --rm runner load --concurrency "$CONCURRENCY" "$@"
    ;;
  summary|gate|publish) normal run --rm runner "$command" "$@" ;;
  traces) evaluation run --rm runner traces "$@" ;;
  eval-down) evaluation down ;;
  switch)
    CONFIG=$1
    case "$CONFIG" in baseline|candidate) ;; *) echo "switch baseline|candidate"; exit 2;; esac
    normal up --detach --wait app
    ;;
  public-check)
    if [ -x .venv/Scripts/python.exe ]; then
      .venv/Scripts/python.exe -B -m nimbus.cli public-check
    else
      uv run --locked python -m nimbus.cli public-check
    fi
    ;;
  clean)
    echo "Deleting ONLY volumes of nimbus-hw3, nimbus-hw3-eval and nimbus-hw3-test."
    normal down --volumes --remove-orphans
    evaluation down --volumes --remove-orphans
    testing down --volumes --remove-orphans
    ;;
  *)
    echo "Usage: bash scripts/hw.sh up|health|seed|smoke|chat|memory|confirm|test|dev|freeze|eval|load"
    echo "       summary|gate|traces|publish|switch baseline|candidate|down|eval-down|clean|public-check"
    ;;
esac
