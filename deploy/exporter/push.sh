#!/usr/bin/env bash
# Sends one file to the server host on standard input, over plain ssh. It goes one way: this
# machine connects out, and the server host holds nothing that could connect back.
#
#   push.sh <file>
#
# On the server host, the authorized_keys entry for this key forces the one command the key
# may run: the receive script, which reads the file from standard input, checks it, and
# answers with one line. That line is this script's output, cut to 2,048 bytes and to plain
# characters: it is the one thing the server host can send to this machine.
#
# One fixed word, receive-export, is sent as the command. The forced command runs instead and
# never looks at it. The word is there for the day the forced command is missing from
# authorized_keys: the far side then fails on a command it cannot run, where with no word at
# all it would start a shell and read the database as that shell's input.
#
# Plain ssh, and not scp, rsync or sftp: each of those needs a helper program or subsystem to
# answer on the far side, and this key is allowed exactly one command there.
#
# Settings, from the environment (export.sh passes them on from its .env file):
#   PUSH_TARGET       user@host of the server host                    required
#   PUSH_KEY          private key file, readable by its owner alone   required
#   PUSH_KNOWN_HOSTS  file pinning the server host's host key         required
#   PUSH_PORT         ssh port                                        default 22
#   PUSH_TIMEOUT      seconds the whole push may take                 default 120
#
# Exit codes:
#   the receive script's, when ssh reached it: 0 published or unchanged, 3 refused, 75 busy
#        or too slow, 64 called wrongly
#   255  ssh could not connect or sign in
#   124  the time ran out (137 if ssh then had to be killed)
#   78   this script would not start: the file or a setting is missing or unsafe
set -euo pipefail

log() { echo "[mcp-export $(date -u +%FT%TZ)] $*"; }

refuse() {
  log "FAILED: push not attempted: $*" >&2
  exit 78
}

# ssh gives spaces, quotes, % and $ in a file name a meaning of their own, so a path is taken
# only if it is absolute and has none of them.
plain_path() {
  case $1 in
    /*) ;;
    *) return 1 ;;
  esac
  case $1 in
    *[[:space:]]* | *\"* | *\'* | *\\* | *%* | *\$*) return 1 ;;
  esac
  return 0
}

[ "$#" -eq 1 ] || refuse "usage: push.sh <file>"
file=$1
# The directory the export writes to belongs to the user inside the export's container. A link
# left there would have this script, which may run as a far more trusted user, send whatever
# the link points at.
if [ -L "$file" ]; then
  refuse "the file to send is a symbolic link"
fi
if [ ! -f "$file" ] || [ ! -s "$file" ]; then
  refuse "there is no file to send, or it is empty"
fi

target=${PUSH_TARGET-}
key=${PUSH_KEY-}
known_hosts=${PUSH_KNOWN_HOSTS-}
port=${PUSH_PORT:-22}
seconds=${PUSH_TIMEOUT:-120}

[ -n "$target" ] || refuse "PUSH_TARGET is not set"
[ -n "$key" ] || refuse "PUSH_KEY is not set"
[ -n "$known_hosts" ] || refuse "PUSH_KNOWN_HOSTS is not set"

# The user is always named. Without one ssh would sign in as whoever runs this script.
case $target in
  -* | *[![:alnum:]@._:-]* | *@*@* | @* | *@) refuse "PUSH_TARGET must look like user@host" ;;
  *@*) ;;
  *) refuse "PUSH_TARGET must look like user@host" ;;
esac
case $port in
  *[!0-9]*) refuse "PUSH_PORT must be a number" ;;
esac
# timeout reads 0 as "no limit", which is the one thing this setting must never mean.
case $seconds in
  *[!0-9]*) refuse "PUSH_TIMEOUT must be a whole number of seconds" ;;
esac
[ "$seconds" -ge 1 ] || refuse "PUSH_TIMEOUT must be at least 1 second"

plain_path "$key" || refuse "PUSH_KEY must be an absolute path without spaces, quotes, % or \$"
plain_path "$known_hosts" ||
  refuse "PUSH_KNOWN_HOSTS must be an absolute path without spaces, quotes, % or \$"

# The key has no passphrase, so the file's permissions are all that protects it. ssh checks
# them too, but only when the file belongs to the user running it. And if the file were
# missing, ssh would go on to try that user's own default keys instead of stopping.
if [ ! -f "$key" ] || [ ! -r "$key" ]; then
  refuse "the key file is missing or cannot be read"
fi
# GNU stat first (Linux), then BSD stat (macOS).
key_mode=$(stat -L -c %a -- "$key" 2> /dev/null || stat -L -f %Lp -- "$key" 2> /dev/null) ||
  refuse "cannot read the key file's permissions"
case $key_mode in
  0 | *00) ;;
  *) refuse "the key file is open to group or others (mode $key_mode); chmod 600 it" ;;
esac

# Without the pinned host key ssh would refuse every host, which looks like an outage.
[ -s "$known_hosts" ] || refuse "the known_hosts file is missing or empty"

ssh_options=(
  # Everything that decides how ssh behaves is on this command line. No configuration file is
  # read, the user's or the system's, so none can change what follows.
  -F /dev/null
  # No terminal. The far side reads a file, not keystrokes.
  -T
  -p "$port"
  # This key and no other: no agent, no default keys, no passwords, nothing to prompt for.
  -i "$key"
  -o IdentitiesOnly=yes
  -o IdentityAgent=none
  -o BatchMode=yes
  -o PreferredAuthentications=publickey
  -o PasswordAuthentication=no
  -o KbdInteractiveAuthentication=no
  # Only the host whose key is pinned. An unknown or changed key ends the push; ssh never
  # asks, and never writes a key down.
  -o StrictHostKeyChecking=yes
  -o "UserKnownHostsFile=$known_hosts"
  -o GlobalKnownHostsFile=/dev/null
  -o UpdateHostKeys=no
  -o CheckHostIP=no
  # A connection that carries one file and nothing else: no forwarding in either direction,
  # no shared connection left open for something else to use, no local command.
  -o ForwardAgent=no
  -o ForwardX11=no
  -o ClearAllForwardings=yes
  -o PermitLocalCommand=no
  -o ControlMaster=no
  -o ControlPath=none
  # Give up on a host that does not answer, or goes quiet halfway.
  -o ConnectTimeout=10
  -o ServerAliveInterval=15
  -o ServerAliveCountMax=3
  -o Compression=no
  -o LogLevel=ERROR
)

# timeout is the backstop for anything the options above do not catch: the whole push ends
# after PUSH_TIMEOUT seconds, and is killed 10 seconds later if it will not end.
#
# The answer is one line of a few hundred bytes. head and tr hold a far side that has been
# taken over to that: it cannot fill this machine's log, and it cannot write terminal control
# characters into it. If head stops reading, ssh is ended by the closed pipe and the push
# counts as failed, which it is.
set +e
timeout -k 10 "$seconds" ssh "${ssh_options[@]}" "$target" receive-export < "$file" 2>&1 |
  head -c 2048 | LC_ALL=C tr -cd '\n\040-\176'
code=${PIPESTATUS[0]}
set -e
exit "$code"
