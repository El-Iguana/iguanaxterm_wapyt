#!/usr/bin/env bash
# Update an IguanaXterm server to the latest release, with a way back.
# Docker or Podman, for containers started with compose. See INSTALL.md §7.
#
#   scripts/update.sh                 update, after asking
#   scripts/update.sh --check         only say whether there is a newer release
#   scripts/update.sh --notice 10     tell everyone, wait 10 minutes, then update
#   scripts/update.sh --yes           don't ask (for a timer)
#
# In order: check the release's signature, pull the exact image it names, stop
# IguanaXterm, back up its data and check the backup, start the new version,
# wait until it answers. If it doesn't, the old version *and* the backup go
# back, because a newer version may already have changed the database.
#
# Bash 3.2 (macOS) has to be able to run this.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RELEASES=https://github.com/El-Iguana/iguanaxterm_wapyt/releases
KEEP=3
# What this script and its compose files can install; a release may ask for more.
UPDATER=1

usage() {
  sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//' | sed '/^Bash 3.2/d'
  cat <<'HELP'
Options:
  --check          report only; change nothing
  --version X.Y.Z  this release instead of the latest (never an older one)
  --min-age DAYS   leave releases younger than this alone (default 0)
  --notice MIN     post a notice to everyone, then wait MIN minutes
  --yes            don't ask
  --engine NAME    docker or podman (default: whichever runs the container)
  --name NAME      the container (default iguanaxterm)
  --backups DIR    where backups go (default backups/updates here)
  --timeout SEC    how long the new version may take to answer (default 180)
HELP
}

CHECK=no VERSION='' MIN_AGE=0 NOTICE=0 YES=no ENGINE='' NAME=iguanaxterm
BACKUPS="$ROOT/backups/updates" TIMEOUT=180 KEY=''
say() { printf '==> %s\n' "$*"; }
die() { printf 'update.sh: %s\n' "$*" >&2; exit 1; }
number() { case "$2" in ''|*[!0-9]*) die "$1 needs a whole number" ;; esac; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=yes; shift; continue ;;
    --yes) YES=yes; shift; continue ;;
    -h|--help) usage; exit 0 ;;
  esac
  [ $# -ge 2 ] || die "$1 needs a value (or is unknown; see --help)"
  case "$1" in
    --version) VERSION="${2#v}" ;;
    --min-age) number "$1" "$2"; MIN_AGE="$2" ;;
    --notice) number "$1" "$2"; NOTICE="$2" ;;
    --engine) ENGINE="$2" ;;
    --name) NAME="$2" ;;
    --backups) BACKUPS="$2" ;;
    --timeout) number "$1" "$2"; TIMEOUT="$2" ;;
    # For tests/update only: another place to look, and the key it signs with.
    --releases) RELEASES="$2" ;;
    --key) KEY="$2" ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift 2
done

# ── what is running ──────────────────────────────────────────────────────────
command -v curl >/dev/null || die "curl is needed"
if [ -z "$ENGINE" ]; then
  for candidate in docker podman; do
    if command -v "$candidate" >/dev/null && "$candidate" container inspect "$NAME" >/dev/null 2>&1; then
      ENGINE="$candidate"; break
    fi
  done
  [ -n "$ENGINE" ] || die "no container named $NAME in Docker or Podman (as this user)"
fi
inspect() { "$ENGINE" container inspect --format "$1" "$NAME"; }
label() { inspect "{{with index .Config.Labels \"$1\"}}{{.}}{{end}}"; }

[ "$(inspect '{{.State.Running}}')" = true ] || die "$NAME isn't running; start it first"
OLD_IMAGE="$(inspect '{{.Image}}')"
DATA="$(inspect '{{range .Mounts}}{{if eq .Destination "/data"}}{{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}')"
PROJECT="$(label com.docker.compose.project)"
SERVICE="$(label com.docker.compose.service)"
FOLDER="$(label com.docker.compose.project.working_dir)"
FILES="$(label com.docker.compose.project.config_files)"

# A throwaway container of the running version: its Python has the libraries,
# so the host needs none. No network, and the data only where it is mounted.
tool() { "$ENGINE" run --rm -i --sig-proxy=false --network none --security-opt label=disable "$@"; }

CURRENT="$(tool --entrypoint python "$OLD_IMAGE" -c \
  'import sys; sys.path.insert(0, "appcode"); from services.about import VERSION; print(VERSION)' </dev/null)" \
  || die "can't tell which version is running"

# Whether $1 is a later version than $2.
later() {
  awk -v a="$1" -v b="$2" 'BEGIN { split(a, x, "."); split(b, y, ".")
    for (i = 1; i <= 3; i++) if (x[i] + 0 != y[i] + 0) exit !(x[i] + 0 > y[i] + 0); exit 1 }'
}

# ── what is out ──────────────────────────────────────────────────────────────
WORK="$(mktemp -d)"
STAGE=before
LOCK=''
BROKEN=no
finish() {
  status=$?
  trap - EXIT
  # Nothing may stop this halfway: not a step that fails, a closed terminal, or
  # a second Ctrl-C. That is ignored here and, with job control, not even
  # delivered to what putting things back runs.
  set +e
  trap '' INT TERM HUP PIPE
  set -m
  case "$STAGE" in
    stopped) say "Nothing was changed; starting IguanaXterm $CURRENT again"
             "$ENGINE" start "$NAME" >/dev/null </dev/null & wait $! ;;
    swapped) roll_back </dev/null & wait $!; [ "$status" -ne 0 ] || status=1 ;;
  esac
  rm -rf "$WORK"
  [ -z "$LOCK" ] || rm -f "$LOCK"
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

if [ -n "$VERSION" ]; then WHERE="$RELEASES/download/v$VERSION"; else WHERE="$RELEASES/latest/download"; fi
for file in release.json release.json.sig; do
  case "$RELEASES" in https:*) PROTO='=https' ;; *) PROTO='=http' ;; esac
  curl -fsSL --proto "$PROTO" --proto-redir "$PROTO" --retry 3 --max-time 60 --max-filesize 1000000 \
    -o "$WORK/$file" "$WHERE/$file" \
    || die "couldn't download $WHERE/$file (offline, or that release has no signed manifest)"
done
# The keys to trust come from the running version, itself checked when it was
# installed, so a new or withdrawn key reaches hosts that never "git pull". This
# folder's copy is for versions that have none, or when this folder is newer.
VERIFIER="$ROOT/appcode/services/release_manifest.py"
HERE="$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$ROOT/appcode/services/about.py")"
if ! later "$HERE" "$CURRENT" \
  && tool --entrypoint cat "$OLD_IMAGE" appcode/services/release_manifest.py \
    </dev/null >"$WORK/verifier" 2>/dev/null; then
  VERIFIER="$WORK/verifier"
fi
tool --entrypoint python "$OLD_IMAGE" - "$(base64 < "$WORK/release.json" | tr -d '\n')" \
  "$(cat "$WORK/release.json.sig")" "$UPDATER" ${KEY:+"$KEY"} \
  < "$VERIFIER" > "$WORK/release" \
  || die "that release can't be trusted; nothing was changed"
field() { sed -n "s/^$1=//p" "$WORK/release"; }
LATEST="$(field version)" NEW_IMAGE="$(field image)" NEW_GUACD="$(field guacd)" PUBLISHED="$(field published)"
[ -z "$VERSION" ] || [ "$VERSION" = "$LATEST" ] || die "asked for $VERSION but the manifest is for $LATEST"

if ! later "$LATEST" "$CURRENT"; then
  [ -z "$VERSION" ] || [ "$LATEST" = "$CURRENT" ] \
    || die "$LATEST is older than the running $CURRENT; the database only moves forward, so restore a backup instead"
  say "IguanaXterm $CURRENT is up to date"; exit 0
fi
AGE=$(( ($(date +%s) - PUBLISHED) / 86400 ))
say "IguanaXterm $LATEST is out ($AGE days old); this is $CURRENT"
if [ "$AGE" -lt "$MIN_AGE" ]; then say "Leaving it until it is $MIN_AGE days old"; exit 0; fi
FAILED="$BACKUPS/$NAME.failed"
if [ "$YES" = yes ] && [ -z "$VERSION" ] && [ "$(cat "$FAILED" 2>/dev/null)" = "$LATEST" ]; then
  # Or a timer would throw everyone off every night.
  say "Leaving it: $LATEST failed here before. To try it again: --version $LATEST"; exit 0
fi
[ "$CHECK" = no ] || exit 0

# ── can this install be updated here? ────────────────────────────────────────
[ -n "$PROJECT" ] && [ -n "$FILES" ] && [ -d "$FOLDER" ] \
  || die "$NAME wasn't started with compose; see INSTALL.md §8 for updating it by hand"
[ -n "$DATA" ] || die "$NAME has nothing mounted at /data, so its data can't be kept"
compose() (
  cd "$FOLDER"
  set -- "$@"
  IFS=,
  args=()
  for file in $FILES; do args+=(-f "$file"); done
  unset IFS
  "$ENGINE" compose -p "$PROJECT" "${args[@]}" "$@"
)
# The name compose starts the app from. The new image gets this name, so the
# compose file doesn't change, and neither does "up -d --build".
IMAGE="$(compose config --images "$SERVICE" 2>/dev/null | head -1)"
[ -n "$IMAGE" ] || die "compose can't read $FILES"
case "$IMAGE" in *@*) die "the compose file pins IguanaXterm by digest ($IMAGE); give it a tag instead" ;; esac

# One update at a time: a timer's may be waiting out its notice.
# The file appears with the process number already in it, or not at all.
MINE="$FOLDER/.update.lock.$$"
ours() {   # whether process $1 is an update, whoever runs it
  if ps -p $$ -o args= >/dev/null 2>&1; then
    case "$(ps -p "$1" -o args= 2>/dev/null || true)" in *update.sh*) return 0 ;; *) return 1 ;; esac
  fi
  kill -0 "$1" 2>/dev/null   # a ps without -p: any live process counts
}
echo $$ > "$MINE" || die "can't write to $FOLDER"
if ! ln "$MINE" "$FOLDER/.update.lock" 2>/dev/null; then
  OWNER="$(cat "$FOLDER/.update.lock" 2>/dev/null || true)"
  if [ -n "$OWNER" ] && ours "$OWNER"; then
    rm -f "$MINE"; die "another update is running (process $OWNER)"
  fi
  # Left by one that was killed. Moved away first: only one run can do that.
  mv "$FOLDER/.update.lock" "$MINE.old" 2>/dev/null || true
  if [ "$(cat "$MINE.old" 2>/dev/null || true)" != "$OWNER" ]; then
    mv "$MINE.old" "$FOLDER/.update.lock"   # someone else's new one, after all
  fi
  rm -f "$MINE.old"
  ln "$MINE" "$FOLDER/.update.lock" 2>/dev/null \
    || { rm -f "$MINE"; die "another update has just started"; }
fi
rm -f "$MINE"
LOCK="$FOLDER/.update.lock"

# guacd: what the compose file itself names (empty: this install has none), and
# what is running now, for going back.
GUACD="$(GANXTERM_GUACD_IMAGE='' compose config --images 2>/dev/null | grep guacamole/guacd || true)"
OLD_GUACD="$("$ENGINE" ps -a --filter "label=com.docker.compose.project=$PROJECT" \
  --filter label=com.docker.compose.service=guacd --format '{{.Names}}' | head -1)"
[ -z "$OLD_GUACD" ] || OLD_GUACD="$("$ENGINE" container inspect --format '{{.Config.Image}}' "$OLD_GUACD")"
ENV_FILE="$FOLDER/.env"
[ ! -L "$ENV_FILE" ] || ENV_FILE="$(readlink -f "$ENV_FILE")"
# What .env has to say for guacd $1: nothing if the compose file names it itself.
wanted_guacd() { [ -z "$GUACD" ] || [ "${GUACD##*@}" = "${1##*@}" ] || echo "$1"; }
env_is_right() {
  [ -z "$GUACD" ] || [ "$(sed -n 's/^GANXTERM_GUACD_IMAGE=//p' "$ENV_FILE" 2>/dev/null | tail -1)" = "$(wanted_guacd "$1")" ]
}
# Only that line, in .env as it is now; the file is replaced whole or not at all.
set_guacd() {
  env_is_right "$1" && return 0
  next="$ENV_FILE.update" line="$(wanted_guacd "$1")"
  if [ -f "$ENV_FILE" ]; then
    cp -p "$ENV_FILE" "$next" \
      && { grep -v '^GANXTERM_GUACD_IMAGE=' "$ENV_FILE" || [ $? -eq 1 ]; } > "$next"
  else
    : > "$next"
  fi && { [ -z "$line" ] || echo "GANXTERM_GUACD_IMAGE=$line" >> "$next"; } \
    && mv -f "$next" "$ENV_FILE" && return 0
  rm -f "$next"; return 1
}
for image in "$NEW_GUACD" "${OLD_GUACD:-$GUACD}"; do
  env_is_right "$image" || { [ -w "$(dirname "$ENV_FILE")" ] && { [ ! -f "$ENV_FILE" ] || [ -w "$ENV_FILE" ]; }; } \
    || die "can't write $ENV_FILE, which has to name another guacd; nothing was changed"
done

if [ "$YES" = no ]; then
  [ -t 0 ] || die "add --yes to update without being asked"
  printf 'Update now? Open terminals and desktops will close. [y/N] '
  read -r answer
  case "$answer" in y|Y|yes) ;; *) say "Nothing was changed"; exit 0 ;; esac
fi

say "Downloading $NEW_IMAGE"
# IX_PULL_OPTIONS: for the test's registry, which has no TLS.
"$ENGINE" pull -q ${IX_PULL_OPTIONS:-} "$NEW_IMAGE" >/dev/null || die "the download failed; nothing was changed"
# By the name compose will ask for, which need not be the running one.
if [ -n "$GUACD" ]; then
  [ "${GUACD##*@}" = "${NEW_GUACD##*@}" ] && WANTED="$GUACD" || WANTED="$NEW_GUACD"
  if ! "$ENGINE" image inspect "$WANTED" >/dev/null 2>&1; then
    say "Downloading $WANTED"
    "$ENGINE" pull -q ${IX_PULL_OPTIONS:-} "$WANTED" >/dev/null || die "the download failed; nothing was changed"
  fi
fi

if [ "$NOTICE" -gt 0 ]; then
  say "Telling everyone, then waiting $NOTICE minutes"
  "$ENGINE" exec "$NAME" python manage.py notice "Updating to version $LATEST." --in "$NOTICE" \
    || die "couldn't post the notice (needs 2.8.0 or later running); nothing was changed"
  sleep $((NOTICE * 60))
fi
[ "$(inspect '{{.Image}}')" = "$OLD_IMAGE" ] || die "$NAME was replaced in the meantime; run this again"

# ── back up ──────────────────────────────────────────────────────────────────
umask 077   # the backup holds the key to every stored password
mkdir -p "$BACKUPS"
STAMP="$NAME-$CURRENT-$(date +%Y%m%d-%H%M%S)"
BACKUP="$BACKUPS/$STAMP.tar"
say "Stopping IguanaXterm $CURRENT and backing up to $BACKUP"
STAGE=stopped
"$ENGINE" stop -t 20 "$NAME" >/dev/null
# Not downloads/: people's saved folders can be huge, and no update touches them.
if ! tool --user 0 --entrypoint tar -v "$DATA:/data:ro" "$OLD_IMAGE" \
    --numeric-owner --exclude=./downloads --exclude=./.restore -C /data -cf - . </dev/null > "$BACKUP" \
  || ! tool --entrypoint python "$OLD_IMAGE" -c '
import sqlite3, sys, tarfile, tempfile
with tempfile.TemporaryDirectory() as work, tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as backup:
    for member in backup:
        name = member.name.removeprefix("./")
        if member.isfile() and name in ("iguanaxterm.db", "iguanaxterm.db-wal"):
            with open(f"{work}/{name}", "wb") as out:
                source = backup.extractfile(member)
                while chunk := source.read(1 << 20):
                    out.write(chunk)
    db = sqlite3.connect(f"{work}/iguanaxterm.db")
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
' < "$BACKUP" >/dev/null; then
  rm -f "$BACKUP"
  die "the backup failed (is the disk full?)"
fi

# ── swap ─────────────────────────────────────────────────────────────────────
# Up and answering, as $1.
answers() {
  waited=0
  while [ "$waited" -lt "$TIMEOUT" ]; do
    if [ "$("$ENGINE" exec "$NAME" python -c \
        'import sys; sys.path.insert(0, "appcode"); from services.about import VERSION; print(VERSION)' \
        2>/dev/null </dev/null)" = "$1" ] \
      && "$ENGINE" exec "$NAME" python manage.py health >/dev/null 2>&1 </dev/null; then
      return 0
    fi
    sleep 2; waited=$((waited + 2))
  done
  return 1
}

# Drop all but the last few of our own backups, each with its image.
prune() {
  ls -1t "$BACKUPS" | awk -v prefix="$NAME-" 'index($0, prefix) == 1 &&
      substr($0, length(prefix) + 1) ~ /^[0-9]+\.[0-9]+\.[0-9]+-[0-9]+-[0-9]+\.tar$/ { sub(/\.tar$/, ""); print }' \
    | tail -n +$((KEEP + 1)) | while read -r old; do
    rm -f "$BACKUPS/$old.tar"
    "$ENGINE" rmi "iguanaxterm-backup:$old" >/dev/null 2>&1 </dev/null || true
  done
}

roll_back() {
  # Not when it was only interrupted: a timer should then try again.
  [ "$BROKEN" = no ] || echo "$LATEST" > "$FAILED"
  say "Going back to IguanaXterm $CURRENT"
  "$ENGINE" logs --tail 20 "$NAME" 2>&1 | sed 's/^/    /' || true
  "$ENGINE" stop -t 20 "$NAME" >/dev/null 2>&1 || true
  # Unpacked beside the database first, so it is only removed once its
  # replacement is there in full.
  if tool --user 0 --entrypoint python -v "$DATA:/data" "$OLD_IMAGE" -c '
import os, shutil, sys, tarfile
os.chdir("/data")
names = ["iguanaxterm.db-wal", "secret.key", "session.key", "iguanaxterm.db"]
shutil.rmtree(".restore", ignore_errors=True)
os.mkdir(".restore", 0o700)
try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as backup:
        for member in backup:
            name = member.name.removeprefix("./")
            if member.isfile() and name in names:
                with open(f".restore/{name}", "wb") as out:
                    shutil.copyfileobj(backup.extractfile(member), out)
                    os.fchown(out.fileno(), member.uid, member.gid)
                    os.fchmod(out.fileno(), member.mode)
                    out.flush()
                    os.fsync(out.fileno())
    assert os.path.getsize(".restore/iguanaxterm.db")
    for old in ("iguanaxterm.db", "iguanaxterm.db-wal", "iguanaxterm.db-shm"):
        if os.path.exists(old):
            os.remove(old)
    for name in names:
        if os.path.exists(f".restore/{name}"):
            os.replace(f".restore/{name}", name)
finally:
    shutil.rmtree(".restore", ignore_errors=True)
' < "$BACKUP" \
    && "$ENGINE" tag "$OLD_IMAGE" "$IMAGE" \
    && set_guacd "${OLD_GUACD:-$GUACD}" \
    && compose up -d --no-build --pull never >/dev/null 2>&1 \
    && answers "$CURRENT"; then
    say "IguanaXterm $CURRENT is running again, with its data as it was"
  else
    printf 'update.sh: GOING BACK FAILED. The data as it was: %s\nThe old image: %s\nINSTALL.md §7 says how to restore them.\n' \
      "$BACKUP" "$OLD_IMAGE" >&2
  fi
  prune
}

say "Starting IguanaXterm $LATEST"
"$ENGINE" tag "$OLD_IMAGE" "iguanaxterm-backup:$STAMP"
STAGE=swapped
"$ENGINE" tag "$NEW_IMAGE" "$IMAGE"
set_guacd "$NEW_GUACD"
compose up -d --no-build --pull never >"$WORK/up" 2>&1 || { BROKEN=yes; cat "$WORK/up" >&2; die "$LATEST didn't start"; }
answers "$LATEST" || { BROKEN=yes; die "$LATEST didn't answer within $TIMEOUT seconds"; }
STAGE=done
say "IguanaXterm $LATEST is running"
rm -f "$FAILED"
prune
