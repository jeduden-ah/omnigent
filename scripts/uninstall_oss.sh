#!/bin/sh

# Omnigent uninstaller. POSIX sh by design so it still works when the Python
# wheel is wedged or PATH is broken.

set -u

MARKER_BEGIN="# >>> Omnigent installer >>>"
MARKER_END="# <<< Omnigent installer <<<"
TAB=$(printf '\t')
GIT_HELPER_MODULE="omnigent.git_credential_github"
TARGETS=""
DRY_RUN=false
YES=false
JSON=false
FORCE=false
PURGE=false
NO_BACKUP=false
PURGE_WORKSPACE=false
MODIFY_EXTERNAL_CONFIG=false
ASSUME_INFERRED=false
DESTRUCTIVE_FLAG=false
EXPLICIT_TARGET=false
DONE=0
SKIPPED=0
FAILED=0
REPORTED=0
EXIT_CODE=0
ACTIONS_FILE="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-actions.XXXXXX")" || exit 1
BACKUPS_FILE="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-backups.XXXXXX")" || exit 1

cleanup() {
  rm -f "$ACTIONS_FILE" "$BACKUPS_FILE"
}
trap cleanup EXIT HUP INT TERM

usage() {
  cat <<'EOF'
Usage: uninstall_oss.sh [cli|state|desktop-data|all ...] [flags]

Flags:
  --purge                    Remove state data (backs up first)
  --purge-workspace          With --purge, also remove ~/omnigent non-interactively
  --dry-run                  Print planned actions only
  --yes                      Non-interactive for auto-removable artifacts
  --json                     Emit a machine-readable summary
  --force                    SIGKILL stubborn processes and override refusals
  --modify-external-config   Allow marker-scoped third-party config edits
  --no-backup                Skip purge backup creation
  --assume-inferred          Allow inferred entries when combined with their gates
EOF
}

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g; s/	/\\t/g'
}

record_action() {
  artifact="$1"
  path="$2"
  planned="$3"
  status="$4"
  gate="$5"
  detail="$6"
  case "$status" in
    done) DONE=$((DONE + 1)) ;;
    skipped) SKIPPED=$((SKIPPED + 1)) ;;
    failed) FAILED=$((FAILED + 1)); EXIT_CODE=1 ;;
    reported) REPORTED=$((REPORTED + 1)) ;;
  esac
  printf '{"artifact":"%s","path":"%s","planned":"%s","status":"%s","gate":%s,"detail":"%s"}\n' \
    "$(json_escape "$artifact")" \
    "$(json_escape "$path")" \
    "$(json_escape "$planned")" \
    "$(json_escape "$status")" \
    "$(if [ -n "$gate" ]; then printf '"%s"' "$(json_escape "$gate")"; else printf 'null'; fi)" \
    "$(json_escape "$detail")" >>"$ACTIONS_FILE"
  if [ "$JSON" != true ]; then
    printf '%s: %s (%s)\n' "$status" "$artifact${path:+ $path}" "$detail"
  fi
}

has_target() {
  case " $TARGETS " in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

add_target() {
  case "$1" in
    all)
      add_target cli
      add_target state
      add_target desktop-data
      ;;
    cli | state | desktop-data)
      if ! has_target "$1"; then
        TARGETS="${TARGETS}${TARGETS:+ }$1"
      fi
      ;;
    *)
      usage >&2
      exit 3
      ;;
  esac
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --purge) PURGE=true; DESTRUCTIVE_FLAG=true; add_target state ;;
    --purge-workspace) PURGE_WORKSPACE=true; DESTRUCTIVE_FLAG=true ;;
    --dry-run) DRY_RUN=true ;;
    --yes) YES=true; DESTRUCTIVE_FLAG=true ;;
    --json) JSON=true ;;
    --force) FORCE=true; DESTRUCTIVE_FLAG=true ;;
    --modify-external-config) MODIFY_EXTERNAL_CONFIG=true; DESTRUCTIVE_FLAG=true ;;
    --no-backup) NO_BACKUP=true; DESTRUCTIVE_FLAG=true ;;
    --assume-inferred) ASSUME_INFERRED=true; DESTRUCTIVE_FLAG=true ;;
    -h | --help) usage; exit 0 ;;
    --*) usage >&2; exit 3 ;;
    *) EXPLICIT_TARGET=true; add_target "$1" ;;
  esac
  shift
done

if [ "$EXPLICIT_TARGET" != true ]; then
  add_target cli
fi

if [ "$DESTRUCTIVE_FLAG" != true ]; then
  DRY_RUN=true
fi

# The data directory as Omnigent spells it: absolute, without empty and "." parts.
state_home() {
  case "${OMNIGENT_DATA_DIR:-}" in
    "") dir="$HOME/.omnigent" ;;
    "~" | "~/"*) dir="$HOME${OMNIGENT_DATA_DIR#"~"}" ;;
    /*) dir="$OMNIGENT_DATA_DIR" ;;
    *) dir="$(pwd -P)/$OMNIGENT_DATA_DIR" ;;
  esac
  printf '%s/\n' "$dir" | sed -e 's#//*#/#g' -e ':dot' -e 's#/\./#/#' -e 't dot' -e 's#\(.\)/$#\1#'
}

is_pid_alive() {
  pid="$1"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  state="$(ps -o stat= -p "$pid" 2>/dev/null | awk 'NR == 1 { print $1 }')"
  case "$state" in
    Z*) return 1 ;;
  esac
  return 0
}

stop_pid() {
  pid="$1"
  origin="$2"
  if ! is_pid_alive "$pid"; then
    record_action process "$origin" stop done "" "already stopped"
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    record_action process "$origin" stop reported "" "would SIGTERM pid $pid"
    return 0
  fi
  kill -TERM "$pid" 2>/dev/null || true
  i=0
  while [ "$i" -lt 50 ]; do
    if ! is_pid_alive "$pid"; then
      record_action process "$origin" stop done "" "stopped pid $pid"
      return 0
    fi
    sleep 0.1
    i=$((i + 1))
  done
  if [ "$FORCE" = true ]; then
    kill -KILL "$pid" 2>/dev/null || true
    record_action process "$origin" stop done "" "SIGKILL sent to pid $pid"
    return 0
  fi
  record_action process "$origin" stop failed "--force" "pid $pid did not stop"
  EXIT_CODE=2
  return 1
}

# Print whether a host holds the lock of its record $1: held, free or unknown. The host
# takes it before it writes a token, and it is free once the host is gone. A process
# that was given the same pid later does not hold it.
host_lock_state() {
  if [ ! -r "$1" ]; then
    echo unknown
  elif command -v flock >/dev/null 2>&1; then
    flock -s -n "$1" true 2>/dev/null
    case "$?" in 0) echo free ;; 1) echo held ;; *) echo unknown ;; esac
  elif command -v perl >/dev/null 2>&1; then # macOS has no flock command
    perl -e '
      use Fcntl ":flock";
      open(my $record, "<", $ARGV[0]) or do { print "unknown\n"; exit };
      print flock($record, LOCK_SH | LOCK_NB) ? "free\n" : $!{EWOULDBLOCK} ? "held\n" : "unknown\n";
    ' "$1"
  else
    echo unknown
  fi
}

# A host that keeps running would write the GitHub token back. Leaves the pids of all
# records in HOST_PIDS.
stop_registered_hosts() {
  HOST_PIDS=" "
  for record in "$1"/daemons/*.json; do
    [ -f "$record" ] || continue
    pid="$(awk -F '[:,]' '/^ *"pid":/ { print $2 + 0; exit }' "$record" 2>/dev/null)"
    [ "${pid:-0}" -gt 0 ] || continue
    HOST_PIDS="$HOST_PIDS$pid "
    if ! is_pid_alive "$pid"; then
      record_action process "$record" stop done "" "already stopped"
      continue
    fi
    case "$(host_lock_state "$record")" in
      held) stop_pid "$pid" "$record" || true ;;
      free) record_action process "$record" stop skipped "" "pid $pid does not hold the lock of this host, so it is another process or a host that is still starting" ;;
      *) record_action process "$record" stop skipped "" "pid $pid could not be checked and is still running; if it is an Omnigent host, stop it and uninstall again" ;;
    esac
  done
}

stop_processes() {
  home_dir="$(state_home)"
  pidfiles="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-pidfiles.XXXXXX")" || return 1
  : >"$pidfiles"
  if [ -d "$home_dir" ]; then
    stop_registered_hosts "$home_dir"
    for root in "$home_dir/run" "$home_dir/daemons" "$home_dir/runners" "$home_dir/local_server"; do
      [ -d "$root" ] || continue
      find "$root" -type f \( -name '*.pid' -o -name 'local_server.pid' \) 2>/dev/null >>"$pidfiles" || true
    done
    for pidfile in "$home_dir/local_server.pid" "$home_dir/host.pid"; do
      [ -f "$pidfile" ] && printf '%s\n' "$pidfile" >>"$pidfiles"
    done
    while IFS= read -r pidfile; do
      [ -n "$pidfile" ] || continue
      pid="$(awk 'NR == 1 { sub(/[^0-9].*$/, ""); print; exit }' "$pidfile" 2>/dev/null || true)"
      # host.pid repeats the pid of a record, which has been dealt with.
      case "$pidfile:$HOST_PIDS" in "$home_dir/host.pid:"*" $pid "*) continue ;; esac
      [ -n "$pid" ] && stop_pid "$pid" "$pidfile" || true
    done <"$pidfiles"
  fi
  if command -v tmux >/dev/null 2>&1; then
    sessions_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-tmux.XXXXXX")" || return 1
    tmux list-sessions -F '#S' >"$sessions_file" 2>/dev/null || true
    while IFS= read -r session; do
      case "$session" in
        omnigent:*)
          if [ "$DRY_RUN" = true ]; then
            record_action tmux "$session" stop reported "" "would kill tmux session"
          elif tmux kill-session -t "$session" 2>/dev/null; then
            record_action tmux "$session" stop done "" "killed tmux session"
          else
            record_action tmux "$session" stop failed "" "failed to kill tmux session"
          fi
          ;;
      esac
    done <"$sessions_file"
    rm -f "$sessions_file"
  fi
  rm -f "$pidfiles"
  if [ "$EXIT_CODE" = 2 ]; then
    return 1
  fi
}

# Whether the service file $1 runs a host of the data directory that is uninstalled.
is_own_service() {
  has_target cli && return 0 # which removes Omnigent for every data directory
  if grep -F OMNIGENT_DATA_DIR "$1" >/dev/null 2>&1; then
    grep -F -e "OMNIGENT_DATA_DIR=$(state_home)\"" -e "<string>$(state_home)</string>" "$1" >/dev/null 2>&1
  else
    [ "$(state_home)" = "$HOME/.omnigent" ]
  fi
}

# Print the recorded services, then the one `omnigent host enable` installs if it has no
# record. Its service manager would restart a host that is only stopped.
launch_agents() {
  manifest="${OMNIGENT_UNINSTALL_LEDGER_MANIFEST:-/dev/null}"
  [ -f "$manifest" ] && awk -F "$TAB" '$1 == "launch_agent"' "$manifest"
  while IFS="$TAB" read -r kind label unit_path; do
    [ -f "$unit_path" ] || continue
    grep -F "$TAB$unit_path$TAB" "$manifest" >/dev/null 2>&1 && continue
    is_own_service "$unit_path" || continue
    printf 'launch_agent\t%s\t%s\t%s\tobserved\thigh\n' "$kind" "$unit_path" "$label"
  done <<EOF
launchd${TAB}ai.omnigent.host${TAB}$HOME/Library/LaunchAgents/ai.omnigent.host.plist
systemd_user${TAB}omnigent-host.service${TAB}${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/omnigent-host.service
EOF
}

unload_launch_agents() {
  agents_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-agents.XXXXXX")" || return 1
  launch_agents >"$agents_file"
  while IFS="$TAB" read -r artifact kind unit_path label source confidence rest; do
    [ "$artifact" = launch_agent ] || continue
    if [ "$DRY_RUN" = true ]; then
      record_action launch_agent "$unit_path" unload reported "" "would unload $kind $label"
      continue
    fi
    case "$kind" in
      launchd)
        if command -v launchctl >/dev/null 2>&1; then
          launchctl bootout "gui/$(id -u)" "$unit_path" >/dev/null 2>&1 || launchctl unload "$unit_path" >/dev/null 2>&1 || true
          record_action launch_agent "$unit_path" unload done "" "requested launchd unload for $label"
        else
          record_action launch_agent "$unit_path" unload skipped "" "launchctl not found"
        fi
        ;;
      systemd_user)
        if command -v systemctl >/dev/null 2>&1; then
          systemctl --user disable --now "$label" >/dev/null 2>&1 || systemctl --user stop "$label" >/dev/null 2>&1 || true
          record_action launch_agent "$unit_path" unload done "" "requested systemd user stop for $label"
        else
          record_action launch_agent "$unit_path" unload skipped "" "systemctl not found"
        fi
        ;;
      *)
        record_action launch_agent "$unit_path" unload skipped "" "unknown launch agent kind $kind"
        ;;
    esac
    if [ -e "$unit_path" ]; then
      if rm -f "$unit_path"; then
        record_action launch_agent "$unit_path" remove done "" "removed unit file"
      else
        record_action launch_agent "$unit_path" remove failed "" "failed to remove unit file"
      fi
    else
      record_action launch_agent "$unit_path" remove skipped "" "unit file already absent"
    fi
  done <"$agents_file"
  rm -f "$agents_file"
}

profile_candidates() {
  printf '%s\n' \
    "$HOME/.zprofile" \
    "$HOME/.zshrc" \
    "$HOME/.bash_profile" \
    "$HOME/.bashrc" \
    "$HOME/.profile" \
    "$HOME/.config/fish/config.fish"
  if [ -d "$HOME/.config/fish/conf.d" ]; then
    find "$HOME/.config/fish/conf.d" -type f -name '*.fish' 2>/dev/null
  fi
}

has_shell_install_signal() {
  [ -n "${OMNIGENT_UNINSTALL_LEDGER_SOURCE:-}" ] && [ "$OMNIGENT_UNINSTALL_LEDGER_SOURCE" != unknown ] && return 0
  [ -f "$(state_home)/installation_id" ] && return 0
  command -v omnigent >/dev/null 2>&1 && return 0
  command -v omni >/dev/null 2>&1 && return 0
  profiles_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-anchor-profiles.XXXXXX")" || return 1
  profile_candidates >"$profiles_file"
  while IFS= read -r profile; do
    if profile_has_block "$profile"; then
      rm -f "$profiles_file"
      return 0
    fi
  done <"$profiles_file"
  rm -f "$profiles_file"
  return 1
}

profile_has_block() {
  [ -f "$1" ] || return 1
  awk -v begin="$MARKER_BEGIN" -v end="$MARKER_END" '
    $0 == begin { found_begin=1 }
    found_begin && $0 == end { found_end=1 }
    END { exit(found_begin && found_end ? 0 : 1) }
  ' "$1"
}

sha256_file() {
  file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$file" | awk '{print $NF}'
  else
    return 1
  fi
}

write_profile_block() {
  profile="$1"
  output="$2"
  awk -v begin="$MARKER_BEGIN" -v end="$MARKER_END" '
    $0 == begin { printing=1 }
    printing { print }
    printing && $0 == end { exit }
  ' "$profile" >"$output"
}

remove_profile_block() {
  profile="$1"
  expected_sha="${2:-}"
  if ! profile_has_block "$profile"; then
    record_action profile_block "$profile" remove skipped "" "marker block absent"
    return 0
  fi
  line_range="$(awk -v begin="$MARKER_BEGIN" -v end="$MARKER_END" '
    $0 == begin { start=NR }
    start && $0 == end { print start "-" NR; exit }
  ' "$profile")"
  if [ "$DRY_RUN" = true ]; then
    record_action profile_block "$profile" remove reported "" "would remove lines $line_range"
    return 0
  fi
  if [ -n "$expected_sha" ]; then
    block_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-block.XXXXXX")" || return 1
    write_profile_block "$profile" "$block_file"
    actual_sha="$(sha256_file "$block_file" 2>/dev/null || true)"
    rm -f "$block_file"
    if [ -z "$actual_sha" ]; then
      record_action profile_block "$profile" remove failed "" "could not verify block hash"
      return 1
    fi
    if [ "$actual_sha" != "$expected_sha" ] && [ "$FORCE" != true ]; then
      record_action profile_block "$profile" remove failed "--force" "marker block hash mismatch; refusing tampered block"
      EXIT_CODE=3
      return 1
    fi
  fi
  backup="$profile.omnigent.bak.$(date -u +%Y%m%dT%H%M%SZ)"
  tmp="$(mktemp "$profile.omnigent.tmp.XXXXXX")" || return 1
  if ! cp "$profile" "$backup"; then
    record_action profile_block "$profile" remove failed "" "failed to write backup"
    return 1
  fi
  if awk -v begin="$MARKER_BEGIN" -v end="$MARKER_END" '
    $0 == begin { skipping=1; found=1; next }
    skipping && $0 == end { skipping=0; next }
    !skipping { print }
    END { exit(found ? 0 : 42) }
  ' "$profile" >"$tmp" && mv "$tmp" "$profile"; then
    record_action profile_block "$profile" remove done "" "block removed, backup at $backup"
  else
    rm -f "$tmp"
    record_action profile_block "$profile" remove failed "" "failed to remove block"
  fi
}

cleanup_profiles() {
  if [ -n "${OMNIGENT_UNINSTALL_LEDGER_MANIFEST:-}" ] && [ -f "$OMNIGENT_UNINSTALL_LEDGER_MANIFEST" ]; then
    while IFS="$TAB" read -r artifact profile expected_sha source confidence rest; do
      [ "$artifact" = profile_block ] || continue
      remove_profile_block "$profile" "$expected_sha"
      [ "$EXIT_CODE" = 3 ] && return 1
    done <"$OMNIGENT_UNINSTALL_LEDGER_MANIFEST"
  else
    profiles_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-profiles.XXXXXX")" || return 1
    profile_candidates >"$profiles_file"
    while IFS= read -r profile; do
      [ -n "$profile" ] || continue
      if profile_has_block "$profile"; then
        remove_profile_block "$profile" ""
        if [ "$EXIT_CODE" = 3 ]; then
          rm -f "$profiles_file"
          return 1
        fi
      fi
    done <"$profiles_file"
    rm -f "$profiles_file"
  fi
}

remove_delimited_external_config() {
  path="$1"
  marker="$2"
  [ -f "$path" ] || { record_action external_config "$path" remove skipped "" "already absent"; return 0; }
  if ! grep -F "$marker" "$path" >/dev/null 2>&1; then
    record_action external_config "$path" remove skipped "" "marker absent"
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    record_action external_config "$path" remove reported "" "would remove marker block $marker"
    return 0
  fi
  backup="$path.omnigent.bak.$(date -u +%Y%m%dT%H%M%SZ)"
  tmp="$(mktemp "$path.omnigent.tmp.XXXXXX")" || return 1
  cp "$path" "$backup" || { record_action external_config "$path" remove failed "" "failed to write backup"; return 1; }
  if awk -v marker="$marker" '
    index($0, marker) && !skipping { skipping=1; found=1; next }
    index($0, marker) && skipping { skipping=0; next }
    !skipping { print }
    END { exit(found && !skipping ? 0 : 42) }
  ' "$path" >"$tmp" && mv "$tmp" "$path"; then
    record_action external_config "$path" remove done "" "removed marker block, backup at $backup"
  else
    rm -f "$tmp"
    record_action external_config "$path" remove failed "" "failed to remove marker block"
  fi
}

remove_keyed_external_config() {
  path="$1"
  marker="$2"
  format="$3"
  [ -f "$path" ] || { record_action external_config "$path" remove skipped "" "already absent"; return 0; }
  if [ "$DRY_RUN" = true ]; then
    record_action external_config "$path" remove reported "" "would remove $marker from $format config"
    return 0
  fi
  if [ "$format" = toml ]; then
    backup="$path.omnigent.bak.$(date -u +%Y%m%dT%H%M%SZ)"
    tmp="$(mktemp "$path.omnigent.tmp.XXXXXX")" || return 1
    cp "$path" "$backup" || { record_action external_config "$path" remove failed "" "failed to write backup"; return 1; }
    if awk -v marker="$marker" '
      $0 == "[" marker "]" || $0 ~ "^\\[" marker "\\." { skipping=1; found=1; next }
      skipping && /^\[/ { skipping=0 }
      !skipping { print }
      END { exit(found ? 0 : 42) }
    ' "$backup" >"$tmp" && mv "$tmp" "$path"; then
      record_action external_config "$path" remove done "" "removed TOML table $marker, backup at $backup"
    else
      rm -f "$tmp"
      record_action external_config "$path" remove skipped "" "TOML table $marker absent"
    fi
    return 0
  fi
  py="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)"
  if [ -z "$py" ]; then
    record_action external_config "$path" remove skipped "" "python not found for structured config edit"
    return 0
  fi
  backup="$path.omnigent.bak.$(date -u +%Y%m%dT%H%M%SZ)"
  cp "$path" "$backup" || { record_action external_config "$path" remove failed "" "failed to write backup"; return 1; }
  if "$py" - "$path" "$marker" "$format" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
marker = sys.argv[2]
fmt = sys.argv[3]
if fmt != "json":
    raise SystemExit(42)
original = path.read_text()
data = json.loads(original)
current = data
parts = marker.split(".")
for part in parts[:-1]:
    current = current.get(part, {}) if isinstance(current, dict) else {}
if not isinstance(current, dict) or parts[-1] not in current:
    raise SystemExit(42)
current.pop(parts[-1])
indent = 2 if "\n  \"" in original else None
path.write_text(json.dumps(data, indent=indent, sort_keys=False) + "\n")
PY
  then
    record_action external_config "$path" remove done "" "removed $marker, backup at $backup"
  else
    record_action external_config "$path" remove skipped "" "unsupported structured format; backup kept at $backup"
  fi
}

# Replace file $1, in one step, with what the function $3 prints for it and $4. It is
# staged in $2, which must not exist yet, privately until it has the file's mode.
replace_file() {
  (umask 077 && set -C && : >"$2") 2>/dev/null || return 1
  mode="$(stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null)"
  if "$3" "$1" "$4" >"$2" && [ -n "$mode" ] && chmod "$mode" "$2" && mv -f "$2" "$1"; then
    return 0
  fi
  rm -f "$2"
  return 1
}

# Print file $1 without our helpers whose line ends with $2, or all of them if it is empty.
print_without_helper() {
  HELPER_END="$2" awk -v marker=" -m $GIT_HELPER_MODULE " '
    function is_ours(text) {
      if (text !~ /^[ \t]*helper[ \t]*=/ || !index(text, marker)) return 0
      wanted = ENVIRON["HELPER_END"]
      return substr(text, length(text) - length(wanted) + 1) == wanted
    }
    { line[NR] = $0 }
    END {
      for (i = 1; i <= NR; i++) {
        if (!is_ours(line[i])) continue
        drop[i] = 1
        first = i
        if (line[i - 1] ~ /^[ \t]*helper[ \t]*=[ \t]*$/) { first = i - 1; drop[first] = 1 }
        next_line = i + 1
        while (next_line <= NR && line[next_line] ~ /^[ \t]*$/) next_line++
        if (line[first - 1] == "[credential \"https://github.com\"]" \
            && (next_line > NR || line[next_line] ~ /^[ \t]*\[/)) drop[first - 1] = 1
      }
      for (i = 1; i <= NR; i++) if (!drop[i]) print line[i]
    }
  ' "$1"
}

# Only GitHub Apps issue ghu_ tokens: the login of gh and personal tokens look different.
print_without_app_tokens() {
  awk '
    /^[^ \t#]/ { in_github = ($1 == "github.com:") }
    !(in_github && $1 == "oauth_token:" && $2 ~ /^ghu_/) { print }
  ' "$1"
}

# How the helper of data directory $1 ends in a git config file: quoted for sh, then for git.
helper_end_for() {
  case "$1" in
    *[!A-Za-z0-9_@%+=:,./-]*) quoted="'$(printf '%s' "$1" | sed "s/'/'\"'\"'/g")'" ;;
    *) quoted="$1" ;;
  esac
  printf ' --data-dir %s"\n' "$(printf '%s' "$quoted" | sed 's/\\/\\\\/g; s/"/\\"/g')"
}

# Remove the credential helpers Omnigent wrote that end with $2, and nothing the user added.
remove_git_credential_helper() {
  path="$1"
  if [ "$(print_without_helper "$path" "$2" 2>/dev/null)" = "$(cat "$path" 2>/dev/null)" ]; then
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    record_action git_credential_helper "$path" remove reported "" "would remove the git credential helper"
    return 0
  fi
  # git takes the same lock before it edits this file.
  if replace_file "$path" "$path.lock" print_without_helper "$2"; then
    record_action git_credential_helper "$path" remove done "" "removed the git credential helper"
  else
    record_action git_credential_helper "$path" remove failed "" "could not lock or write the file; delete the entries with $GIT_HELPER_MODULE by hand"
  fi
}

# Remove the GitHub App tokens gh has for github.com. gh's own logins stay.
remove_gh_token() {
  path="$1"
  if [ "$(print_without_app_tokens "$path" 2>/dev/null)" = "$(cat "$path" 2>/dev/null)" ]; then
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    record_action gh_token "$path" remove reported "" "would remove the brokered GitHub token"
    return 0
  fi
  if replace_file "$path" "$path.omnigent.tmp.$$" print_without_app_tokens ""; then
    record_action gh_token "$path" remove done "" "removed the brokered GitHub token; run gh auth login to use gh again"
  else
    record_action gh_token "$path" remove failed "" "could not write the file; run gh auth logout"
  fi
}

# The file `git config --global` writes, as Omnigent resolves it.
global_git_config() {
  if [ "${GIT_CONFIG_GLOBAL+set}" = set ]; then
    printf '%s\n' "$GIT_CONFIG_GLOBAL"
  elif [ ! -e "$HOME/.gitconfig" ] && [ -e "${XDG_CONFIG_HOME:-$HOME/.config}/git/config" ]; then
    printf '%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/git/config"
  else
    printf '%s\n' "$HOME/.gitconfig"
  fi
}

resolve_link() {
  if [ -L "$1" ]; then readlink -f "$1"; else printf '%s\n' "$1"; fi
}

# Print format and path of each recorded GitHub credential, tab separated.
recorded_github_credentials() {
  if [ -n "${OMNIGENT_UNINSTALL_LEDGER_MANIFEST:-}" ] && [ -f "$OMNIGENT_UNINSTALL_LEDGER_MANIFEST" ]; then
    awk -F "$TAB" -v OFS="$TAB" '
      $1 == "external_config" && ($4 == "git_credential_helper" || $4 == "gh_token") { print $4, $2 }
    ' "$OMNIGENT_UNINSTALL_LEDGER_MANIFEST"
    return 0
  fi
  # Run without the CLI: read the ledgers, which hold one sorted JSON key per line.
  for ledger in "$(state_home)/install_ledger.json" "$(state_home)/install_ledger.backfill.json"; do
    [ -f "$ledger" ] || continue
    awk -v OFS="$TAB" '
      function value(line) {
        sub(/^[^:]*:[ ]*"?/, "", line); sub(/"?,?$/, "", line)
        gsub(/\\"/, "\"", line); gsub(/\\\\/, "\\", line)
        return line
      }
      /^ *"format":/ { format = value($0) }
      /^ *"path":/ {
        if (format == "git_credential_helper" || format == "gh_token") print format, value($0)
        format = ""
      }
    ' "$ledger"
  done
}

# Remove what gives git and gh the owner's GitHub token. No gate: without Omnigent the
# helper only breaks git, and the token would stay usable.
cleanup_github_credentials() {
  data_dir="$(state_home)"
  helper_end=""
  if ! has_target cli; then # only this data directory goes, so other hosts keep their helper
    helper_end="$(helper_end_for "$data_dir")"
  fi
  credentials_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-github.XXXXXX")" || return 1
  {
    recorded_github_credentials
    # The usual places too, in case a host could not record them.
    printf 'git_credential_helper\t%s\n' "$(resolve_link "$(global_git_config)")"
    if has_target cli || ls "$data_dir"/run/git-credentials/*.gh-logins >/dev/null 2>&1; then
      printf 'gh_token\t%s\n' "$(resolve_link "${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh}/hosts.yml")"
    fi
  } | awk '!seen[$0]++' >"$credentials_file"
  while IFS="$TAB" read -r format path; do
    [ -f "$path" ] || continue
    if [ ! -r "$path" ]; then
      record_action "$format" "$path" remove skipped "" "cannot read the file"
      continue
    fi
    case "$format" in
      git_credential_helper) remove_git_credential_helper "$path" "$helper_end" ;;
      gh_token) remove_gh_token "$path" ;;
    esac
  done <"$credentials_file"
  rm -f "$credentials_file"
}

cleanup_external_configs() {
  [ -n "${OMNIGENT_UNINSTALL_LEDGER_MANIFEST:-}" ] && [ -f "$OMNIGENT_UNINSTALL_LEDGER_MANIFEST" ] || return 0
  while IFS="$TAB" read -r artifact path marker format expected_sha source confidence rest; do
    [ "$artifact" = external_config ] || continue
    case "$format" in
      git_credential_helper | gh_token) continue ;; # see cleanup_github_credentials
    esac
    if [ "$MODIFY_EXTERNAL_CONFIG" != true ]; then
      record_action external_config "$path" remove skipped "--modify-external-config" "gate not provided"
      continue
    fi
    if { [ "$source" = inferred ] || [ "$confidence" = low ] || [ "$confidence" = medium ]; } && [ "$ASSUME_INFERRED" != true ]; then
      record_action external_config "$path" remove skipped "--assume-inferred" "confidence gate not provided"
      continue
    fi
    if [ "$format" = delimited_block ]; then
      remove_delimited_external_config "$path" "$marker"
    else
      remove_keyed_external_config "$path" "$marker" "$format"
    fi
  done <"$OMNIGENT_UNINSTALL_LEDGER_MANIFEST"
}

archive_path_for() {
  target="$1"
  if [ -n "${XDG_STATE_HOME:-}" ]; then
    backup_root="$XDG_STATE_HOME/omnigent-backups"
  else
    backup_root="$HOME/.omnigent-backups"
  fi
  mkdir -p "$backup_root" || return 1
  ts="$(date -u +%Y-%m-%dT%H-%M-%SZ)"
  base="$(printf '%s' "$target" | sed 's/[^A-Za-z0-9._-]/_/g; s/^_*//; s/_*$//')"
  if command -v zstd >/dev/null 2>&1; then
    printf '%s/%s-%s-%s.tar.zst\n' "$backup_root" "$ts" "$base" "$$"
  else
    printf '%s/%s-%s-%s.tar.gz\n' "$backup_root" "$ts" "$base" "$$"
  fi
}

backup_path() {
  target="$1"
  [ -e "$target" ] || return 0
  if [ "$NO_BACKUP" = true ]; then
    return 0
  fi
  archive="$(archive_path_for "$target")" || return 1
  parent="$(dirname "$target")"
  base="$(basename "$target")"
  case "$archive" in
    *.tar.zst)
      tar_tmp="$(mktemp "$archive.tar.XXXXXX")" || return 1
      if ! tar -cf "$tar_tmp" -C "$parent" "$base"; then
        rm -f "$tar_tmp" "$archive"
        return 1
      fi
      if ! zstd -q -o "$archive" "$tar_tmp"; then
        rm -f "$tar_tmp" "$archive"
        return 1
      fi
      rm -f "$tar_tmp"
      ;;
    *.tar.gz)
      tar -czf "$archive" -C "$parent" "$base" || return 1
      ;;
  esac
  printf '%s\n' "$archive" >>"$BACKUPS_FILE"
  record_action backup "$target" archive done "" "restore with: tar -xf $archive -C $parent"
}

remove_tree() {
  artifact="$1"
  path="$2"
  gate="$3"
  if [ ! -e "$path" ]; then
    record_action "$artifact" "$path" remove skipped "" "already absent"
    return 0
  fi
  if [ -n "$gate" ]; then
    record_action "$artifact" "$path" remove skipped "$gate" "gate not provided"
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    size="$(du -sk "$path" 2>/dev/null | awk '{print $1 " KiB"}' || printf unknown)"
    record_action "$artifact" "$path" remove reported "" "would remove $size"
    return 0
  fi
  if backup_path "$path" && rm -rf "$path"; then
    record_action "$artifact" "$path" remove done "" "removed"
  else
    record_action "$artifact" "$path" remove failed "" "failed to remove"
  fi
}

desktop_paths() {
  case "$(uname -s)" in
    Darwin)
      printf '%s\n' \
        "$HOME/Library/Application Support/Omnigent" \
        "$HOME/Library/Caches/Omnigent" \
        "$HOME/Library/Logs/Omnigent"
      ;;
    *)
      printf '%s\n' \
        "${XDG_CONFIG_HOME:-$HOME/.config}/Omnigent" \
        "${XDG_CACHE_HOME:-$HOME/.cache}/Omnigent" \
        "${XDG_STATE_HOME:-$HOME/.local/state}/Omnigent"
      ;;
  esac
}

purge_state() {
  remove_tree state "$(state_home)" ""
  workspace="$HOME/omnigent"
  if [ -e "$workspace" ]; then
    if [ "$PURGE_WORKSPACE" = true ]; then
      remove_tree workspace "$workspace" ""
    elif [ "$YES" = true ]; then
      record_action workspace "$workspace" remove skipped "--purge-workspace" "workspace kept"
    elif [ "$DRY_RUN" = true ]; then
      record_action workspace "$workspace" remove reported "--purge-workspace" "would prompt separately"
    else
      printf 'Remove workspace %s? [y/N] ' "$workspace" >/dev/tty 2>/dev/null || true
      answer=
      IFS= read -r answer </dev/tty 2>/dev/null || true
      case "$answer" in
        y | Y | yes | YES | Yes) remove_tree workspace "$workspace" "" ;;
        *) record_action workspace "$workspace" remove skipped "--purge-workspace" "workspace kept" ;;
      esac
    fi
  fi
}

purge_desktop_data() {
  desktop_file="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-desktop.XXXXXX")" || return 1
  desktop_paths >"$desktop_file"
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    remove_tree desktop_data "$path" ""
  done <"$desktop_file"
  rm -f "$desktop_file"
}

report_shared_deps() {
  for dep in uv node npm tmux bwrap databricks; do
    dep_path="$(command -v "$dep" 2>/dev/null || true)"
    if [ -n "$dep_path" ]; then
      record_action shared_dep "$dep" report reported "" "present at $dep_path; not removed"
    fi
  done
}

uninstall_wheel() {
  if [ "$DRY_RUN" = true ]; then
    record_action wheel omnigent remove reported "" "would run uv tool uninstall omnigent"
    return 0
  fi
  if ! command -v uv >/dev/null 2>&1; then
    if ! command -v omnigent >/dev/null 2>&1 && ! command -v omni >/dev/null 2>&1; then
      record_action wheel omnigent remove skipped "" "already absent"
      return 0
    fi
    record_action wheel omnigent remove failed "" "uv not found; remove the tool manually"
    return 1
  fi
  uv_output="$(mktemp "${TMPDIR:-/tmp}/omnigent-uninstall-uv.XXXXXX")" || return 1
  if uv tool uninstall omnigent >"$uv_output" 2>&1; then
    rm -f "$uv_output"
    record_action wheel omnigent remove done "" "uv tool uninstall omnigent"
  else
    output="$(cat "$uv_output" 2>/dev/null || true)"
    rm -f "$uv_output"
    case "$output" in
      *'not installed'* | *'No tool'* | *'not found'*)
        record_action wheel omnigent remove skipped "" "already absent"
        ;;
      *)
        record_action wheel omnigent remove failed "" "uv tool uninstall failed: $output"
        ;;
    esac
  fi
}

emit_json() {
  printf '{\n'
  printf '  "schema_version": 1,\n'
  printf '  "dry_run": %s,\n' "$DRY_RUN"
  printf '  "ledger_source": "%s",\n' "${OMNIGENT_UNINSTALL_LEDGER_SOURCE:-unknown}"
  printf '  "actions": [\n'
  first=true
  if [ -f "$ACTIONS_FILE" ]; then
    while IFS= read -r line; do
      if [ "$first" = true ]; then first=false; else printf ',\n'; fi
      printf '    %s' "$line"
    done <"$ACTIONS_FILE"
  fi
  printf '\n  ],\n'
  printf '  "backups": ['
  first=true
  if [ -f "$BACKUPS_FILE" ]; then
    while IFS= read -r line; do
      if [ "$first" = true ]; then first=false; else printf ','; fi
      printf '"%s"' "$(json_escape "$line")"
    done <"$BACKUPS_FILE"
  fi
  printf '],\n'
  printf '  "summary": {"done": %s, "skipped": %s, "failed": %s, "reported": %s},\n' "$DONE" "$SKIPPED" "$FAILED" "$REPORTED"
  printf '  "exit_code": %s\n' "$EXIT_CODE"
  printf '}\n'
}

if ! has_shell_install_signal; then
  record_action anchor omnigent detect failed "" "no Omnigent install detected"
  EXIT_CODE=3
  [ "$JSON" = true ] && emit_json
  exit "$EXIT_CODE"
fi

unload_launch_agents
if ! stop_processes; then
  [ "$JSON" = true ] && emit_json
  exit "$EXIT_CODE"
fi

if has_target cli; then
  cleanup_profiles
  if [ "$EXIT_CODE" = 3 ]; then
    [ "$JSON" = true ] && emit_json
    exit "$EXIT_CODE"
  fi
  cleanup_external_configs
fi
if has_target cli || { has_target state && [ "$PURGE" = true ]; }; then
  # Before the state goes, because the ledger in it says which files to look at.
  cleanup_github_credentials
fi
if has_target state; then
  if [ "$PURGE" = true ]; then
    purge_state
  else
    record_action state "$(state_home)" remove skipped "--purge" "state preserved"
  fi
fi
if has_target desktop-data; then
  purge_desktop_data
fi
report_shared_deps
if has_target cli; then
  uninstall_wheel
fi

if [ "$JSON" = true ]; then
  emit_json
elif [ "$DRY_RUN" = true ]; then
  printf 'Preview only — nothing was changed. Re-run with --yes to apply CLI cleanup, or --purge --yes to remove state.\n'
elif [ -f "$BACKUPS_FILE" ]; then
  while IFS= read -r backup; do
    printf 'backup: %s\n' "$backup"
  done <"$BACKUPS_FILE"
fi

exit "$EXIT_CODE"
