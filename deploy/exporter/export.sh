#!/usr/bin/env bash
# Daily export, run from cron on the website's machine: build mcp.db here, then send it one
# way to the server host. Safe to run at any time and as often as you like: the export reads a
# snapshot, never the live database, and only replaces mcp.db when the new one checks out. The
# server host checks the file again before it serves it.
#
# The push runs whatever the export said, as long as there is a file to send. After a failed
# export that file is the previous good one, which the server host answers with "unchanged".
# That is how a push that failed yesterday is tried again today.
#
# Exit codes. An export failure wins over a push failure:
#   0   exported, and pushed if a push is configured
#   2   export: a banned term, or the banned-pattern list no longer matches the website's
#   3   export: the result looked wrong; needs a person
#   75  export: the source was not readable right now; the next run will try again
#   76  the export was fine but the push did not finish; the next run sends the file again.
#       (If the connection dropped after the whole file had arrived, the server host may have
#       published it all the same. This machine cannot see that, and the next run is then
#       answered "unchanged".)
#
# Settings come from the .env file beside this script (see .env.example). An environment
# variable of the same name wins over the file, even when it is set to nothing.
set -euo pipefail
cd "$(dirname "$0")"
here=$PWD

log() { echo "[mcp-export $(date -u +%FT%TZ)] $*"; }

# --- Settings ------------------------------------------------------------------------------

file_EXPORT_OUT_DIR=""
file_PUSH_TARGET=""
file_PUSH_PORT=""
file_PUSH_KEY=""
file_PUSH_KNOWN_HOSTS=""
file_PUSH_TIMEOUT=""
file_PUSH_AS=""

# Reads the settings this script needs out of .env. The file is read as text, one line at a
# time, and a value is only ever copied: nothing in it is run, so a $(...) in the file is
# just characters. Sourcing it would run whatever it contained, as the user cron runs as.
#
# The rules are the plain part of Compose's own, which reads the same file: blank lines and
# lines starting with # are skipped, "export " before a key is allowed, a later line for the
# same key wins, one pair of quotes around a value is removed, and an unquoted value ends at
# " #".
read_env_file() {
  local line key value
  [ -f .env ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    line=${line#"${line%%[![:space:]]*}"}
    case $line in
      '' | '#'*) continue ;;
      *=*) ;;
      *) continue ;;
    esac

    key=${line%%=*}
    case $key in
      export[[:space:]]*) key=${key#export} ;;
    esac
    key=${key#"${key%%[![:space:]]*}"}
    key=${key%"${key##*[![:space:]]}"}

    value=${line#*=}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    case $value in
      \"*\" | \'*\') ;;
      *)
        value=${value%%[[:space:]]#*}
        value=${value%"${value##*[![:space:]]}"}
        ;;
    esac
    case $value in
      \"*\")
        value=${value#\"}
        value=${value%\"}
        ;;
      \'*\')
        value=${value#\'}
        value=${value%\'}
        ;;
    esac

    case $key in
      EXPORT_OUT_DIR) file_EXPORT_OUT_DIR=$value ;;
      PUSH_TARGET) file_PUSH_TARGET=$value ;;
      PUSH_PORT) file_PUSH_PORT=$value ;;
      PUSH_KEY) file_PUSH_KEY=$value ;;
      PUSH_KNOWN_HOSTS) file_PUSH_KNOWN_HOSTS=$value ;;
      PUSH_TIMEOUT) file_PUSH_TIMEOUT=$value ;;
      PUSH_AS) file_PUSH_AS=$value ;;
    esac
  done < .env
}

read_env_file

# ${NAME-...} keeps a variable that is set in the environment, even to nothing. That is how
# `PUSH_TARGET= ./export.sh` runs one export without pushing.
EXPORT_OUT_DIR=${EXPORT_OUT_DIR-$file_EXPORT_OUT_DIR}
PUSH_TARGET=${PUSH_TARGET-$file_PUSH_TARGET}
PUSH_PORT=${PUSH_PORT-$file_PUSH_PORT}
PUSH_KEY=${PUSH_KEY-$file_PUSH_KEY}
PUSH_KNOWN_HOSTS=${PUSH_KNOWN_HOSTS-$file_PUSH_KNOWN_HOSTS}
PUSH_TIMEOUT=${PUSH_TIMEOUT-$file_PUSH_TIMEOUT}
PUSH_AS=${PUSH_AS-$file_PUSH_AS}

# --- The push ------------------------------------------------------------------------------

# push <file>: hands the file to push.sh, which checks its settings and does the sending.
push() {
  export PUSH_TARGET PUSH_PORT PUSH_KEY PUSH_KNOWN_HOSTS PUSH_TIMEOUT
  if [ -n "$PUSH_AS" ]; then
    # As a user with no rights on this machine, so that the ssh client, the one program here
    # that talks to another host, does not run as the user that runs cron and Docker.
    # sudo starts a command with a clean environment, so the settings are named for it to
    # carry across. -n: fail at once, never wait for a password nobody will type.
    sudo -n -u "$PUSH_AS" \
      --preserve-env=PUSH_TARGET,PUSH_PORT,PUSH_KEY,PUSH_KNOWN_HOSTS,PUSH_TIMEOUT \
      -- "$here/push.sh" "$1" < /dev/null
  else
    "$here/push.sh" "$1" < /dev/null
  fi
}

# --- Export, then push ---------------------------------------------------------------------

# </dev/null: without it, docker would swallow the rest of a script fed over ssh.
export_code=0
docker compose run --rm --no-deps -T export < /dev/null || export_code=$?
if [ "$export_code" -ne 0 ]; then
  log "FAILED: export exited with $export_code"
fi

out_file=$EXPORT_OUT_DIR/mcp.db
push_code=0
if [ -z "$PUSH_TARGET" ]; then
  log "push is not configured (PUSH_TARGET is empty): nothing was sent"
elif [ -z "$EXPORT_OUT_DIR" ] || [ ! -f "$out_file" ]; then
  # Expected after a failed first export. After a good one it means EXPORT_OUT_DIR here and
  # the directory Compose mounted are not the same place, which a person has to sort out.
  log "FAILED: nothing to push: there is no mcp.db in EXPORT_OUT_DIR"
  push_code=1
else
  push "$out_file" || push_code=$?
  if [ "$push_code" -ne 0 ]; then
    log "FAILED: push exited with $push_code"
  else
    log "push finished"
  fi
fi

if [ "$export_code" -ne 0 ]; then
  exit "$export_code"
fi
if [ "$push_code" -ne 0 ]; then
  log "FAILED: the push did not finish (exit 76); the next run sends the file again"
  exit 76
fi
exit 0
