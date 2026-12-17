#!/bin/bash
# sixm-sftp-account.sh - the per-instance SFTP account for a FasterMP instance.
#
#   sixm-sftp-account.sh add <name> <data_dir> <dash_data_dir> [--rotate]
#   sixm-sftp-account.sh remove <name>
#
# One SFTP-only sshd (sshd-sftp.service, port 2222) serves every account:
#
#   * the account is a host user named <name> with uid 10001 - the uid the
#     server container writes as, so uploads keep the owner the container wants
#   * the user is chrooted to /home/sftp/<name>, which holds a bind mount of
#     the instance's data directory at /data. The chroot must be a root-owned
#     directory (sshd refuses anything else) and the instance root is not one:
#     it holds the panel's .env and the console log
#   * password only, no shell, no forwarding, one group (sixmftp)
#   * the details the dashboard shows go to <dash_data_dir>/ftp.json (0600)
set -euo pipefail

PORT=2222
HOME_ROOT=/home/sftp
CONF_DIR=/etc/sixm-sftp
SSHD_CONF=/etc/ssh/sshd_config_sftp
SSHD_UNIT=sshd-sftp.service
GROUP=sixmftp
DATA_UID=10001

die() { echo "sixm-sftp-account: $*" >&2; exit 1; }
say() { echo "sftp: $*"; }

conf_of() { printf '%s/%s.conf' "$CONF_DIR" "$1"; }
data_of() { head -n 1 "$(conf_of "$1")" 2>/dev/null || true; }

ensure_group() {
  getent group "$GROUP" >/dev/null || groupadd -r "$GROUP"
}

gen_password() {
  # 24 letters and digits - no punctuation to mis-type or quote
  local p
  p=$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)
  [ ${#p} -ge 24 ] || die "could not generate a password"
  printf '%s' "$p"
}

write_sshd_config() {
  # every Match block is regenerated from the conf dir, so the file is always
  # exactly the accounts that exist and never grows duplicates
  local tmp n
  tmp=$(mktemp)
  cat > "$tmp" <<EOF
# FasterMP instance SFTP. Written by sixm-sftp-account.sh - do not edit.
Port $PORT
PidFile /run/sshd-sftp.pid
HostKey /etc/ssh/ssh_host_ed25519_key
HostKey /etc/ssh/ssh_host_rsa_key
PermitRootLogin no
PubkeyAuthentication no
PasswordAuthentication yes
KbdInteractiveAuthentication no
AuthenticationMethods password
UsePAM yes
AllowGroups $GROUP
AllowAgentForwarding no
AllowTcpForwarding no
AllowStreamLocalForwarding no
X11Forwarding no
PermitTunnel no
PermitTTY no
PrintMotd no
UseDNS no
LogLevel VERBOSE
Subsystem sftp internal-sftp
EOF
  for c in "$CONF_DIR"/*.conf; do
    [ -e "$c" ] || continue
    n=$(basename "$c" .conf)
    cat >> "$tmp" <<EOF

Match User $n
    ChrootDirectory $HOME_ROOT/$n
    ForceCommand internal-sftp -d /data
EOF
  done
  sshd -t -f "$tmp" || { rm -f "$tmp"; die "the sshd config did not validate"; }
  install -m 600 -o root -g root "$tmp" "$SSHD_CONF"
  rm -f "$tmp"
}

reload_sshd() {
  systemctl daemon-reload
  if systemctl is-active --quiet "$SSHD_UNIT"; then
    systemctl reload "$SSHD_UNIT" || systemctl restart "$SSHD_UNIT"
  else
    systemctl enable --now "$SSHD_UNIT"
  fi
}

# ------------------------------------------------------------------- add ----
add_account() {           # name data_dir dash_data_dir [--rotate]
  local n=$1 data=$2 dashdata=$3 rotate=${4:-}
  [[ "$n" =~ ^[a-z0-9][a-z0-9_-]{0,19}$ ]] || die "bad account name: $n"
  [ -d "$data" ] || die "no data directory $data"
  [ -d "$dashdata" ] || die "no dashboard data directory $dashdata"

  ensure_group
  install -d -m 755 -o root -g root "$HOME_ROOT" "$CONF_DIR"
  printf '%s\n' "$data" > "$(conf_of "$n")"
  install -d -m 755 -o root -g root "$HOME_ROOT/$n"
  if ! mountpoint -q "$HOME_ROOT/$n/data"; then
    install -d -m 755 -o root -g root "$HOME_ROOT/$n/data"
    mount --bind "$data" "$HOME_ROOT/$n/data"
  fi

  if id -u "$n" >/dev/null 2>&1; then
    say "account $n already exists"
  else
    useradd -M -o -u "$DATA_UID" -g "$GROUP" -d "$HOME_ROOT/$n" \
            -s /sbin/nologin -c "FasterMP SFTP for $n" "$n"
    say "account $n created (uid $DATA_UID, group $GROUP)"
  fi

  # keep the password that is already on record unless asked to rotate
  local json="$dashdata/ftp.json" pw=""
  if [ -f "$json" ] && [ "$rotate" != "--rotate" ]; then
    pw=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("password") or "")' "$json" 2>/dev/null || true)
  fi
  if [ -z "$pw" ] || [ "$rotate" = "--rotate" ]; then
    pw=$(gen_password)
    say "password set$([ "$rotate" = "--rotate" ] && echo " (rotated)")"
  else
    say "keeping the password already on record"
  fi
  printf '%s:%s\n' "$n" "$pw" | chpasswd

  write_sshd_config
  reload_sshd

  python3 - "$json" "$n" "$PORT" "$pw" <<'PY'
import json, sys, time
path, name, port, pw = sys.argv[1:5]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"user": name, "password": pw, "port": int(port),
               "path": "/data", "updated": int(time.time())}, fh, indent=2)
PY
  chmod 600 "$json"
  say "details written to $json"
  sshd -t -f "$SSHD_CONF"
  systemctl is-active --quiet "$SSHD_UNIT" || die "sshd-sftp is not running"
  say "account $n ready on port $PORT"
}

# ---------------------------------------------------------------- remove ----
remove_account() {        # name
  local n=$1 jsonconf
  jsonconf=$(conf_of "$n")
  if [ -e "$jsonconf" ]; then rm -f "$jsonconf"; fi
  if mountpoint -q "$HOME_ROOT/$n/data"; then
    umount "$HOME_ROOT/$n/data" 2>/dev/null || umount -l "$HOME_ROOT/$n/data"
  fi
  if [ -d "$HOME_ROOT/$n" ]; then rm -rf "$HOME_ROOT/$n"; fi
  if id -u "$n" >/dev/null 2>&1; then
    # -f: every account shares uid 10001 (the container's), so any running
    # process of that uid makes plain userdel refuse. -f still removes the
    # entry and only prints the warning.
    userdel -f "$n" 2>/dev/null || say "could not delete user $n"
  fi
  if [ -f "$SSHD_CONF" ]; then
    write_sshd_config
    reload_sshd
  fi
  say "account $n removed"
}

case "${1:-}" in
  add)
    [ $# -ge 4 ] || die "usage: $0 add <name> <data_dir> <dash_data_dir> [--rotate]"
    add_account "$2" "$3" "$4" "${5:-}" ;;
  remove)
    [ $# -ge 2 ] || die "usage: $0 remove <name>"
    remove_account "$2" ;;
  *)
    grep '^#' "$0" | sed -n '2,16p' | sed 's/^# \{0,1\}//'
    exit 2 ;;
esac
