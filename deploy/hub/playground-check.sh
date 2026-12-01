#!/usr/bin/env bash
# Checks of the Docker playground on the real hub (spec 023; RUNBOOK.md, "Docker playground").
# Prints PASS/FAIL per check and exits non-zero if any check fails. Prints no key.
#
#   playground-check.sh [machine|app] [options]   on VM 105; without a mode, both
#     machine: settings    the PLAYGROUND_SSH_* settings have the form the app reads
#              ssh         the machine answers with the pinned host key and takes the key
#              restricted  the key opens terminals and forwards and nothing else
#              docker      the machine's user can use Docker
#              pull        a public image is pulled by name                        (AC-25)
#              port        with --port: a container publishes it to the network
#     app:     api         one api container with one worker process
#              samples     the sample projects are in the api image
#              address     the app allows frames at PUBLIC_BASE_URL, where they load
#              encoded     the hub's proxy passes %2f on as it is                   (AC-16)
#              status      the app says the machine is up; needs a connected session
#
#   playground-check.sh outside --url URL --port N ADDRESS...   on a host outside, no .env.hub
#              app         the app answers there, so this host has a network
#              view        a browser view without a session is refused             (AC-26)
#              closed      N and the SSH port answer at none of the addresses      (AC-26)
#
#   --env-file PATH    the deployment's env file (default .env.hub)
#   --url URL          the app's address (default: PUBLIC_BASE_URL from the env file)
#   --image NAME       the image to pull (default hello-world:latest)
#   --port N           a port a container publishes on the machine
#   --ssh-port N       outside: the machine's SSH port (default 22)
# `status` reads an admin's session cookie from COLLAB_ADMIN_COOKIE, or asks for it.
set -euo pipefail
export LC_ALL=C
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PROJECT="${COMPOSE_PROJECT_NAME:-collab}"
SAMPLES="messages static-page web-app"

usage() { echo "playground-check: $1" >&2; exit 2; }
number() { [[ $1 =~ ^[0-9]{1,5}$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535)); }

mode=all url="" image=hello-world:latest port="" ssh_port=22 env_file="$ROOT/.env.hub"
addresses=()
case "${1:-}" in machine | app | outside) mode="$1"; shift ;; esac
while (($#)); do
  case "$1" in --*) (($# > 1)) || usage "$1 needs a value" ;; esac
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --url) url="$2"; shift 2 ;;
    --image) image="$2"; shift 2 ;;
    --port) port="$2"; shift 2 ;;
    --ssh-port) ssh_port="$2"; shift 2 ;;
    -*) usage "unknown argument $1" ;;
    *)
      [[ $mode == outside ]] || usage "unknown argument $1"
      addresses+=("$1"); shift ;;
  esac
done
[[ -z $port ]] || number "$port" || usage "--port takes a port number"
number "$ssh_port" || usage "--ssh-port takes a port number"
# Both become part of a command on the machine or of a curl configuration.
[[ $image =~ ^[a-z0-9][A-Za-z0-9._/:@-]*$ ]] || usage "--image takes an image name"
if [[ $mode == outside ]]; then
  [[ -n $url && -n $port ]] || usage "outside needs --url and --port"
  ((${#addresses[@]})) || usage "outside needs the addresses to try"
  for address in "${addresses[@]}"; do
    [[ $address =~ ^[A-Za-z0-9.:-]+$ && $address != -* ]] || usage "not an address: $address"
  done
else
  [[ -f $env_file ]] || usage "no env file $env_file"
fi

tools="curl"
[[ $mode == outside ]] || tools="curl docker ssh ssh-keygen base64"
for tool in $tools; do
  command -v "$tool" >/dev/null || usage "$tool is not installed here"
done

failed=0
pass() { printf 'PASS  %-10s %s\n' "$1" "$2"; }
fail() { printf 'FAIL  %-10s %s\n' "$1" "$2"; failed=1; }

# A value of the env file; of several, the last, as compose takes it.
setting() {
  local value
  value="$(sed -n "s/^$1=//p" "$env_file" | tail -n 1 | tr -d '\r')"
  case "$value" in
    \"*\" | \'*\') value="${value#?}"; value="${value%?}" ;;
  esac
  sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' <<<"$value"
}
# What the machine answers is untrusted: one short line of plain characters.
plain() { tr '\n' ' ' | tr -cd ' -~' | cut -c 1-200 | sed 's/ *$//'; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

web() { curl -q -sS --noproxy '*' --connect-timeout 5 --max-time 20 "$@"; }
# The status and the headers of a request, whose body is thrown away.
answer() { web --path-as-is -o /dev/null -D - "$1" 2>/dev/null | tr -d '\r' || true; }
status_of() { awk 'NR == 1 { print $2 }' <<<"$1"; }
policy_of() { sed -n 's/^[Cc]ontent-[Ss]ecurity-[Pp]olicy: //p' <<<"$1"; }
# The app's own refusal of a view without a valid token: 403, and isolated.
refused_view() { [[ $(status_of "$1") == 403 && $(policy_of "$1") == "sandbox "* ]]; }

# ---- The machine ----------------------------------------------------------------------

remote() {
  ssh -F none -i "$work/key" -p "$ssh_to_port" -l "$ssh_user" \
    -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o ClearAllForwardings=yes \
    -o ControlMaster=no -o ControlPath=none \
    -o StrictHostKeyChecking=yes -o HostKeyAlias=playground -o CheckHostIP=no \
    -o UpdateHostKeys=no -o UserKnownHostsFile="$work/known_hosts" \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=10 -o ServerAliveInterval=10 \
    -o LogLevel=ERROR -- "$ssh_host" "$1" </dev/null 2>"$work/stderr"
}

check_settings() {
  local wrong="" host_key blob begin
  ssh_host="$(setting PLAYGROUND_SSH_HOST)"
  ssh_to_port="$(setting PLAYGROUND_SSH_PORT)"
  ssh_to_port="${ssh_to_port:-22}"
  ssh_user="$(setting PLAYGROUND_SSH_USER)"
  host_key="$(setting PLAYGROUND_SSH_HOST_KEY)"
  [[ $ssh_host =~ ^[A-Za-z0-9:][A-Za-z0-9.:-]*$ ]] || wrong+=" PLAYGROUND_SSH_HOST"
  number "$ssh_to_port" || wrong+=" PLAYGROUND_SSH_PORT"
  [[ $ssh_user =~ ^[A-Za-z_][A-Za-z0-9_.-]{0,31}$ ]] || wrong+=" PLAYGROUND_SSH_USER"

  # The base64 of an OpenSSH private key without a passphrase.
  begin="-----BEGIN OPENSSH PRIVATE KEY-----"
  if ! setting PLAYGROUND_SSH_KEY | base64 -d >"$work/key" 2>/dev/null ||
    [[ "$(head -n 1 "$work/key" | tr -d '\0\r')" != "$begin" ]] ||
    ! ssh-keygen -y -P "" -f "$work/key" >"$work/key.pub" 2>/dev/null; then
    wrong+=" PLAYGROUND_SSH_KEY"
  fi
  # The line of the machine's ssh_host_*_key.pub.
  if [[ $host_key =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))\ +[A-Za-z0-9+/]+=*(\ .*)?$ ]] &&
    ssh-keygen -l -f /dev/stdin <<<"$host_key" >/dev/null 2>&1; then
    blob="${host_key#* }"
    printf 'playground %s %s\n' "${host_key%% *}" "${blob%% *}" >"$work/known_hosts"
  else
    wrong+=" PLAYGROUND_SSH_HOST_KEY"
  fi
  if [[ -z $wrong ]]; then pass settings "host, port, user and both keys have the right form"
  else fail settings "missing or malformed:$wrong"; return 1; fi
}

check_ssh() {
  if remote true >/dev/null; then pass ssh "the machine has the pinned host key and takes the key"; return; fi
  if grep -q "Host key verification failed" "$work/stderr"; then
    fail ssh "the machine's host key is not the one in PLAYGROUND_SSH_HOST_KEY"
  elif grep -q "Permission denied" "$work/stderr"; then
    fail ssh "the machine refuses the key or the user"
  else
    fail ssh "no connection to the machine; is it on, and does its SSH server answer here?"
  fi
  return 1
}

check_restricted() {
  local blob lines
  blob="$(awk '{ print $2 }' "$work/key.pub")"
  lines="$(remote 'cat ~/.ssh/authorized_keys' | grep -F -- "$blob" || true)"
  if [[ -z $lines ]]; then fail restricted "the key is not in ~/.ssh/authorized_keys"
  elif grep -q -v '^restrict,pty,port-forwarding ' <<<"$lines"; then
    fail restricted "the key's line must start with: restrict,pty,port-forwarding"
  else pass restricted "the key's line is restrict,pty,port-forwarding"; fi
}

check_docker() {
  local version
  if version="$(remote "docker version --format '{{.Server.Version}}'" | plain)"; then
    pass docker "Docker $version answers"
  else
    fail docker "Docker does not answer; is $ssh_user in group docker?"
    return 1
  fi
}

# An image that wasn't there before is removed again.
check_pull() {
  local had=""
  if remote "docker image inspect $image" >/dev/null; then had=1; fi
  if remote "docker pull -q $image" >/dev/null; then
    pass pull "$image"
    [[ -n $had ]] || remote "docker image rm $image" >/dev/null || true
  else
    fail pull "$image: $(tail -n 1 "$work/stderr" | plain)"
  fi
}

check_port() {
  local bound
  bound="$(remote "docker ps -q --filter publish=$port | xargs -r -n 1 docker port" || true)"
  if grep -q -E -- "/tcp -> (0\.0\.0\.0|\[::\]):$port\$" <<<"$bound"; then
    pass port "a container publishes $port; now run the outside check while it does"
  else
    fail port "no container publishes $port to the network"
  fi
}

check_machine() {
  check_settings && check_ssh || return 0
  check_restricted
  check_docker || return 0
  check_pull
  if [[ -n $port ]]; then check_port; fi
}

# ---- The app --------------------------------------------------------------------------

check_api() {
  local ids command
  ids="$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" \
    --filter label=com.docker.compose.service=api || true)"
  if [[ $(wc -w <<<"$ids") -ne 1 ]]; then
    fail api "$(($(wc -w <<<"$ids"))) api containers run in project $PROJECT, expected 1"
    return
  fi
  command="$(docker inspect -f '{{json .Config.Cmd}}' "$ids")"
  # Whatever else the command says, uvicorn must be told one worker.
  if [[ $command == *'"--workers","1"'* ]]; then pass api "one api container, one worker process"
  else fail api "the api does not run with --workers 1"; fi

  local sample missing=""
  for sample in $SAMPLES; do
    docker exec "$ids" test -f "/app/playground/samples/$sample/Dockerfile" 2>/dev/null ||
      missing+=" $sample"
  done
  if [[ -z $missing ]]; then pass samples "in the image: $SAMPLES"
  else fail samples "not in the image:$missing"; fi
}

check_address() {
  local public policy
  public="$(setting PUBLIC_BASE_URL)"
  public="${public%/}"
  policy="$(policy_of "$(answer "$url/")")"
  if [[ " $policy " == *" $public/api/playground/view/ "* ]]; then
    pass address "$url shows pages at PUBLIC_BASE_URL"
  else
    fail address "$url does not answer, or allows no frame at PUBLIC_BASE_URL"
  fi
}

# A container page may ask for `..%2f..%2f` below its own address. A proxy that decodes and
# tidies the path before it routes would send that to another part of the app, or to the
# sign-in. Every form must get the app's refusal of the unknown token.
check_encoded() {
  local base="$url/api/playground/view/playground-check" path="${url#*://}" ups="" slash tail
  local bad=""
  path="${path#*/}"
  [[ "$path" != "${url#*://}" ]] || path=""
  if ! refused_view "$(answer "$base/")"; then
    fail encoded "a view without a valid token is not refused as the app does it"
    return
  fi
  for slash in %2f %2F %5c %252f; do
    # Out of token, view, playground and api, then of the app's own path.
    ups="..$slash..$slash..$slash..$slash"
    refused_view "$(answer "$base/${ups}api${slash}me")" || bad+=" ${slash}:app"
    refused_view "$(answer "$base/${ups}api/me")" || bad+=" ${slash}:app/"
    local rest="$path"
    while [[ -n $rest ]]; do
      ups+="..$slash"
      if [[ $rest == */* ]]; then rest="${rest#*/}"; else rest=""; fi
    done
    tail="auth/realms/hub"
    refused_view "$(answer "$base/$ups$tail")" || bad+=" ${slash}:sign-in"
    refused_view "$(answer "$base/$ups${tail//\//$slash}")" || bad+=" ${slash}:sign-in/"
  done
  if [[ -z $bad ]]; then pass encoded "encoded slashes stay below the view's address"
  else fail encoded "led elsewhere:$bad"; fi
}

check_status() {
  local cookie="${COLLAB_ADMIN_COOKIE:-}" body machine
  if [[ -z $cookie && -t 0 ]]; then
    read -r -s -p "An admin's collab_session cookie (not shown): " cookie
    echo
  fi
  if [[ ! $cookie =~ ^[A-Za-z0-9+/=._-]+$ ]]; then
    fail status "needs an admin's collab_session cookie"
    return
  fi
  # Through the standard input: a command line can be read by others.
  body="$(printf 'header = "Cookie: collab_session=%s"\n' "$cookie" |
    web -f -K - "$url/api/playground/status" 2>/dev/null || true)"
  machine="$(sed -n 's/.*"machine":"\([a-z]*\)".*/\1/p' <<<"$body")"
  if [[ $machine == up ]]; then pass status "the app says the machine is up"
  elif [[ -n $machine ]]; then fail status "the app says the machine is $machine; connect a session first"
  else fail status "$url gave no status; is this the cookie of an admin signed in now?"; fi
}

check_app() {
  check_api
  check_address
  check_encoded
  check_status
}

# ---- From outside ---------------------------------------------------------------------

# curl's time_connect stays 0 unless something accepted the connection, whatever it spoke.
check_closed() {
  local address host tried code connected open="" unknown=""
  for address in "${addresses[@]}"; do
    host="$address"
    [[ $host != *:* ]] || host="[$host]"
    for tried in "$ssh_port" "$port"; do
      code=0
      connected="$(web -o /dev/null --max-time 10 -w '%{time_connect}' "http://$host:$tried/" \
        2>/dev/null)" || code=$?
      if [[ $code == 3 || $code == 6 ]]; then unknown+=" $address"
      elif [[ ! $connected =~ ^0[.,]?0*$ ]]; then open+=" $address:$tried"; fi
    done
  done
  if [[ -n $unknown ]]; then fail closed "no such address:$unknown"
  elif [[ -n $open ]]; then fail closed "reachable from here:$open"
  else pass closed "$ssh_port and $port answer at none of: ${addresses[*]}"; fi
}

check_outside() {
  if web -f -o /dev/null "$url/api/me" 2>/dev/null; then pass app "$url answers here"
  else fail app "$url does not answer here, so nothing that fails here says anything"; fi
  if refused_view "$(answer "$url/api/playground/view/playground-check/")"; then
    pass view "a browser view without a session is refused"
  else
    fail view "a browser view without a session is not refused as the app does it"
  fi
  check_closed
}

if [[ $mode != outside && -z $url ]]; then url="$(setting PUBLIC_BASE_URL)"; fi
url="${url%/}"
if [[ $mode != machine && ! $url =~ ^https?://[A-Za-z0-9.:/_~-]+$ ]]; then
  usage "PUBLIC_BASE_URL or --url is not an address"
fi
case "$mode" in
  machine) check_machine ;;
  app) check_app ;;
  outside) check_outside ;;
  all) check_machine; check_app ;;
esac
exit "$failed"
