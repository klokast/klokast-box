# The NanoKVM half of ansible/bin/nanokvm-virtual-media, for the BusyBox sh of
# the device. The caller sends it to `ssh ... sh -s` after one assignment for
# each parameter, because an argument list is public to each local process:
#   action data_dir image_arg media_mode read_mode verify_sha512_sidecar
#   image_sha512 upload_url_b64 upload_name sha512_url_b64 replace_existing allow_http
#   load_after_upload delete_sidecar hid_payload_b64 hid_layout
#   login_payload_b64 token_b64 mint_account_b64 api_user check_deps_for
#   show_progress reset_password_payload_b64 api_password_out
# Keep it that way inside this file: give a secret to a command through stdin,
# its environment or an owner-only file. printf is a shell builtin here.
set -eu

image_none="/dev/mmcblk0p3"
mount_device="/sys/kernel/config/usb_gadget/g0/functions/mass_storage.disk0/lun.0/file"
cdrom_flag="/sys/kernel/config/usb_gadget/g0/functions/mass_storage.disk0/lun.0/cdrom"
ro_flag="/sys/kernel/config/usb_gadget/g0/functions/mass_storage.disk0/lun.0/ro"
inquiry_string="/sys/kernel/config/usb_gadget/g0/functions/mass_storage.disk0/lun.0/inquiry_string"
udc_path="/sys/kernel/config/usb_gadget/g0/UDC"
nanokvm_service="/etc/init.d/S95nanokvm"

fail() {
  printf 'remote_error=%s\n' "$*" >&2
  exit 1
}

decode_b64() {
  printf '%s' "$1" | base64 -d
}

read_state_file() {
  if [ -e "$1" ]; then
    tr -d '\n' <"$1"
  fi
}

gadget_available() {
  for path in "$mount_device" "$cdrom_flag" "$ro_flag" "$inquiry_string" "$udc_path"; do
    [ -e "$path" ] || return 1
  done
}

require_gadget() {
  gadget_available || fail "NanoKVM USB gadget state is not available"
}

require_data_dir() {
  [ -d "$data_dir" ] || fail "NanoKVM data directory does not exist: $data_dir"
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || fail "$1 is not available on NanoKVM"
}

list_images() {
  require_data_dir
  ls -td "$data_dir"/*.iso "$data_dir"/*.img 2>/dev/null || true
}

service_pids() {
  pidof NanoKVM-Server 2>/dev/null || pgrep -f NanoKVM-Server 2>/dev/null || true
}

listener_lines() {
  if command -v ss >/dev/null 2>&1; then
    ss -lntp 2>/dev/null | awk '/:80|:443/ {print}'
  elif command -v netstat >/dev/null 2>&1; then
    netstat -lntp 2>/dev/null | awk '/:80|:443/ {print}'
  fi
}

probe_http_code() {
  local url="$1"

  command -v curl >/dev/null 2>&1 || return 0
  curl -kfsSI -o /dev/null -w '%{http_code}' "$url" 2>/dev/null || true
}

wait_for_web() {
  local code
  local i=0

  command -v curl >/dev/null 2>&1 || return 0
  while [ "$i" -lt 30 ]; do
    code="$(probe_http_code "https://127.0.0.1/")"
    case "$code" in
      2*|3*) return 0 ;;
    esac
    code="$(probe_http_code "http://127.0.0.1/")"
    case "$code" in
      2*|3*) return 0 ;;
    esac
    i=$((i + 1))
    sleep 1
  done
  return 1
}

validate_url_scheme_remote() {
  local url="$1"
  local label="$2"

  case "$url" in
    https://*) return 0 ;;
    http://*)
      [ "$allow_http" = "1" ] || fail "$label must use https:// unless --allow-http is set"
      return 0
      ;;
    *) fail "$label must be an absolute http:// or https:// URL" ;;
  esac
}

redact_url() {
  local url="$1"
  local redacted

  redacted="${url%%\#*}"
  redacted="${redacted%%\?*}"
  printf '%s\n' "$redacted"
}

normalize_image_path() {
  local requested="$1"
  local image_path

  [ -n "$requested" ] || fail "image name is required"
  case "$requested" in
    *"/../"*|*".."*"/"*|*"/."|*"/./"*) fail "image path must not contain dot path components: $requested" ;;
  esac
  case "$requested" in
    /*)
      image_path="$requested"
      ;;
    */*)
      fail "image must be a basename or an absolute path under $data_dir: $requested"
      ;;
    *)
      image_path="$data_dir/$requested"
      ;;
  esac
  case "$image_path" in
    "$data_dir"/*) ;;
    *) fail "image path must be under $data_dir: $image_path" ;;
  esac
  case "$image_path" in
    *.iso|*.img) ;;
    *) fail "image must end in .iso or .img: $image_path" ;;
  esac
  [ -f "$image_path" ] || fail "image does not exist: $image_path"
  printf '%s\n' "$image_path"
}

validate_target_image_name() {
  local name="$1"

  [ -n "$name" ] || fail "target image name is required"
  case "$name" in
    .*|*/*|*".. "*|*".."*|*" "*) fail "target image must be a simple basename: $name" ;;
  esac
  case "$name" in
    *.iso|*.img) ;;
    *) fail "target image must end in .iso or .img: $name" ;;
  esac
  case "$name" in
    *[!A-Za-z0-9._-]*) fail "target image contains unsupported characters: $name" ;;
  esac
}

verify_sha512_sidecar() {
  local image_path="$1"

  [ -f "$image_path.sha512" ] || fail "missing SHA512 sidecar: $image_path.sha512"
  verify_sha512_file "$image_path" "$image_path.sha512"
}

verify_sha512_file() {
  local file_path="$1"
  local checksum_path="$2"
  local expected

  expected="$(awk 'NR == 1 {print $1}' "$checksum_path")"
  [ -n "$expected" ] || fail "empty SHA512 sidecar: $checksum_path"
  check_sha512 "$file_path" "$expected" "$checksum_path"
}

# Hash the content of FILE and compare it with EXPECTED, which DECLARED_BY holds.
check_sha512() {
  local file_path="$1"
  local expected="$2"
  local declared_by="$3"
  local actual

  require_cmd sha512sum
  actual="$(sha512sum "$file_path")" || fail "cannot calculate the SHA-512 of $file_path"
  actual="${actual%% *}"
  [ "$actual" = "$expected" ] ||
    fail "the SHA-512 of $file_path is $actual, but $declared_by has $expected"
}

download_file() {
  local url="$1"
  local dest="$2"
  local label="$3"

  if command -v curl >/dev/null 2>&1; then
    if [ "$show_progress" = "1" ]; then
      printf 'nanokvm: downloading %s from %s\n' "$label" "$(redact_url "$url")" >&2
      curl -fL --progress-bar --connect-timeout 20 --retry 2 --output "$dest" "$url"
      printf 'nanokvm: downloaded %s\n' "$label" >&2
    else
      curl -fsSL --connect-timeout 20 --retry 2 --output "$dest" "$url"
    fi
  elif command -v wget >/dev/null 2>&1; then
    if [ "$show_progress" = "1" ]; then
      printf 'nanokvm: downloading %s from %s\n' "$label" "$(redact_url "$url")" >&2
      case "$(wget --help 2>&1 || true)" in
        *"--progress"*) wget --progress=bar:force:noscroll -O "$dest" "$url" ;;
        *) wget -O "$dest" "$url" ;;
      esac
      printf 'nanokvm: downloaded %s\n' "$label" >&2
    else
      wget -q -O "$dest" "$url"
    fi
  else
    fail "curl or wget is required on NanoKVM"
  fi
}

write_inquiry() {
  local product="$1"

  printf '%-8s%-16s%s' "NanoKVM" "$product" "0520" >"$inquiry_string"
}

reset_usb_gadget() {
  local udc

  require_gadget
  : >"$udc_path"
  sleep 0.1
  udc="$(ls /sys/class/udc 2>/dev/null | head -n 1 || true)"
  [ -n "$udc" ] || fail "no USB device controller found under /sys/class/udc"
  printf '%s' "$udc" >"$udc_path"
  sleep 0.1
}

unload_media() {
  local previous_file
  local previous_cdrom
  local previous_ro
  local changed="false"

  require_gadget
  previous_file="$(read_state_file "$mount_device")"
  previous_cdrom="$(read_state_file "$cdrom_flag")"
  previous_ro="$(read_state_file "$ro_flag")"

  if [ "$previous_file" != "$image_none" ] || [ "$previous_cdrom" != "0" ] || [ "$previous_ro" != "0" ]; then
    changed="true"
    printf '\n' >"$mount_device"
    printf '0' >"$ro_flag"
    printf '0' >"$cdrom_flag"
    write_inquiry "USB Mass Storage"
    printf '%s' "$image_none" >"$mount_device"
    reset_usb_gadget
  fi

  printf '%s\n' "$changed"
}

resolve_media_flags() {
  local image_path="$1"
  local cdrom
  local ro

  case "$media_mode" in
    auto)
      case "$image_path" in
        *.iso) cdrom="1" ;;
        *) cdrom="0" ;;
      esac
      ;;
    cdrom) cdrom="1" ;;
    disk) cdrom="0" ;;
    *) fail "unknown media mode: $media_mode" ;;
  esac

  case "$read_mode" in
    auto)
      if [ "$cdrom" = "1" ]; then
        ro="1"
      else
        ro="0"
      fi
      ;;
    read-only) ro="1" ;;
    read-write) ro="0" ;;
    *) fail "unknown read mode: $read_mode" ;;
  esac

  if [ "$cdrom" = "1" ] && [ "$ro" != "1" ]; then
    fail "CD-ROM media must be read-only"
  fi

  printf '%s %s\n' "$cdrom" "$ro"
}

mount_image() {
  local selected_image="$1"
  local previous_file
  local previous_cdrom
  local previous_ro
  local desired_cdrom
  local desired_ro
  local changed="false"

  require_gadget
  set -- $(resolve_media_flags "$selected_image")
  desired_cdrom="$1"
  desired_ro="$2"
  previous_file="$(read_state_file "$mount_device")"
  previous_cdrom="$(read_state_file "$cdrom_flag")"
  previous_ro="$(read_state_file "$ro_flag")"

  if [ "$previous_file" != "$selected_image" ] || [ "$previous_cdrom" != "$desired_cdrom" ] || [ "$previous_ro" != "$desired_ro" ]; then
    changed="true"
    printf '\n' >"$mount_device"
    printf '%s' "$desired_ro" >"$ro_flag"
    printf '%s' "$desired_cdrom" >"$cdrom_flag"
    if [ "$desired_cdrom" = "1" ]; then
      write_inquiry "USB CD/DVD-ROM"
    else
      write_inquiry "USB Mass Storage"
    fi
    printf '%s' "$selected_image" >"$mount_device"
    reset_usb_gadget
  fi

  printf '%s\n' "$changed"
}

print_state() {
  local state_action="$1"
  local changed="$2"
  local selected_image="$3"
  local previous_file="$4"
  local current_file=""
  local current_name=""
  local cdrom=""
  local ro=""
  local mounted="false"
  local gadget_state="false"
  local service_running="false"
  local pids=""
  local listeners=""
  local image
  local udc=""

  if gadget_available; then
    gadget_state="true"
    current_file="$(read_state_file "$mount_device")"
    cdrom="$(read_state_file "$cdrom_flag")"
    ro="$(read_state_file "$ro_flag")"
    udc="$(read_state_file "$udc_path")"
    if [ -n "$current_file" ] && [ "$current_file" != "$image_none" ]; then
      mounted="true"
      current_name="$(basename "$current_file")"
    fi
  fi

  pids="$(service_pids | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
  if [ -n "$pids" ]; then
    service_running="true"
  fi
  listeners="$(listener_lines | tr '\n' ';' | sed 's/;*$//')"

  printf 'action=%s\n' "$state_action"
  printf 'changed=%s\n' "$changed"
  printf 'data_dir=%s\n' "$data_dir"
  printf 'gadget_available=%s\n' "$gadget_state"
  printf 'mounted=%s\n' "$mounted"
  printf 'mounted_file=%s\n' "$current_file"
  printf 'mounted_name=%s\n' "$current_name"
  printf 'previous_file=%s\n' "$previous_file"
  printf 'cdrom=%s\n' "$cdrom"
  printf 'ro=%s\n' "$ro"
  printf 'selected_image=%s\n' "$selected_image"
  printf 'udc=%s\n' "$udc"
  printf 'service_running=%s\n' "$service_running"
  printf 'service_pids=%s\n' "$pids"
  printf 'listeners=%s\n' "$listeners"
  printf 'https_status=%s\n' "$(probe_http_code "https://127.0.0.1/")"
  printf 'http_status=%s\n' "$(probe_http_code "http://127.0.0.1/")"
  for image in $(list_images); do
    printf 'available_image=%s\n' "$image"
  done
}

check_one_dependency() {
  local name="$1"

  if command -v "$name" >/dev/null 2>&1; then
    printf 'dependency=remote:%s:present\n' "$name"
  else
    printf 'dependency=remote:%s:missing\n' "$name"
    printf 'missing_dependency=remote:%s\n' "$name"
  fi
}

check_any_dependency() {
  local label="$1"
  shift
  local tool

  for tool in "$@"; do
    if command -v "$tool" >/dev/null 2>&1; then
      printf 'dependency=remote:%s:present\n' "$tool"
      return 0
    fi
  done

  printf 'dependency=remote:%s:missing\n' "$label"
  printf 'missing_dependency=remote:%s\n' "$label"
}

check_deps_for_action() {
  local target="$1"
  local tool

  printf 'changed=false\n'
  case "$target" in
    ""|common)
      for tool in sh awk sed tr ls basename dirname rm mv cp chmod cat; do
        check_one_dependency "$tool"
      done
      ;;
    status)
      check_one_dependency curl
      ;;
    upload-url)
      check_any_dependency "curl-or-wget" curl wget
      for tool in awk mktemp mv rm wc; do
        check_one_dependency "$tool"
      done
      ;;
    delete)
      check_one_dependency rm
      ;;
    load|unload|usb-reset)
      for tool in ls sleep; do
        check_one_dependency "$tool"
      done
      ;;
    hid-paste)
      for tool in base64 curl mktemp python3 rm wc; do
        check_one_dependency "$tool"
      done
      ;;
    mint-token)
      for tool in base64 cp chmod curl mktemp python3 rm; do
        check_one_dependency "$tool"
      done
      ;;
    reset-api-password)
      for tool in base64 cp chmod curl mktemp passwd python3 rm; do
        check_one_dependency "$tool"
      done
      ;;
    *)
      fail "unknown dependency target: $target"
      ;;
  esac
}

ensure_tools() {
  local csv="$1"
  local old_ifs="$IFS"
  local tool

  IFS=","
  for tool in $csv; do
    [ -n "$tool" ] || continue
    check_one_dependency "$tool"
  done
  IFS="$old_ifs"
}

api_check_ok() {
  local response="$1"
  local context="$2"

  RESPONSE="$response" CONTEXT="$context" python3 - <<'PY'
import json
import os
import sys

context = os.environ["CONTEXT"]
try:
    rsp = json.loads(os.environ["RESPONSE"])
except Exception as exc:
    raise SystemExit(f"{context}: invalid JSON response: {exc}")
if rsp.get("code") != 0:
    raise SystemExit(f"{context}: {rsp}")
PY
}

# POST to the local API with the login token. curl reads the cookie from stdin.
api_post() {
  local token="$1"
  local path="$2"
  shift 2

  printf 'cookie = "nano-kvm-token=%s"\n' "$token" |
    curl -kfsS --config - -X POST "https://127.0.0.1$path" "$@"
}

login_with_payload() {
  local payload_b64="$1"
  local response

  require_cmd base64
  require_cmd curl
  require_cmd python3
  response="$(
    decode_b64 "$payload_b64" |
      curl -kfsS -X POST https://127.0.0.1/api/auth/login \
        -H 'Content-Type: application/json' \
        --data @-
  )"
  RESPONSE="$response" python3 - <<'PY'
import json
import os

rsp = json.loads(os.environ["RESPONSE"])
if rsp.get("code") != 0:
    raise SystemExit(f"NanoKVM login failed: {rsp}")
print(rsp["data"]["token"])
PY
}

mint_token() {
  local backup="/tmp/klokast-pwd-backup-$$"
  local had_pwd="false"
  local token

  require_cmd base64
  require_cmd cp
  require_cmd chmod
  require_cmd curl
  require_cmd python3
  [ -n "$mint_account_b64" ] || fail "--mint-token requires a generated account payload"
  [ -n "$login_payload_b64" ] || fail "--mint-token requires a generated login payload"

  restore_pwd() {
    if [ "$had_pwd" = "true" ]; then
      cp "$backup" /etc/kvm/pwd
      chmod 0644 /etc/kvm/pwd
      rm -f "$backup"
    else
      rm -f /etc/kvm/pwd
    fi
  }

  if [ -f /etc/kvm/pwd ]; then
    cp /etc/kvm/pwd "$backup"
    had_pwd="true"
  fi
  trap restore_pwd EXIT
  decode_b64 "$mint_account_b64" >/etc/kvm/pwd
  chmod 0644 /etc/kvm/pwd
  token="$(login_with_payload "$login_payload_b64")"
  restore_pwd
  trap - EXIT
  printf '%s\n' "$token"
}

resolve_hid_token() {
  if [ -n "$token_b64" ]; then
    decode_b64 "$token_b64"
    return 0
  fi

  if [ -n "$mint_account_b64" ]; then
    mint_token
    return 0
  fi

  if [ -n "$login_payload_b64" ]; then
    login_with_payload "$login_payload_b64"
    return 0
  fi

  fail "HID paste requires --api-password-file, --token-file, or --mint-token"
}

change_password_with_token() {
  local token="$1"
  local payload_b64="$2"
  local response

  require_cmd base64
  require_cmd curl
  require_cmd mktemp
  require_cmd rm
  require_cmd python3
  [ -n "$token" ] || fail "password reset requires a NanoKVM token"
  [ -n "$payload_b64" ] || fail "password reset requires a generated password payload"

  change_json="$(mktemp /tmp/nanokvm-password.XXXXXX)"
  decode_b64 "$payload_b64" >"$change_json"
  response="$(
    api_post "$token" /api/auth/password \
      -H 'Content-Type: application/json' \
      --data @"$change_json"
  )"
  rm -f "$change_json"
  api_check_ok "$response" "password reset"
}

reset_api_password() {
  change_json=""
  local backup="/tmp/klokast-pwd-reset-backup-$$"
  local had_pwd="false"
  local token
  local reset_auth_method

  require_cmd base64
  require_cmd cp
  require_cmd chmod
  require_cmd curl
  require_cmd mktemp
  require_cmd passwd
  require_cmd python3
  require_cmd rm
  [ -n "$reset_password_payload_b64" ] || fail "--reset-api-password requires a generated password payload"

  reset_restore_original_pwd() {
    if [ "$had_pwd" = "true" ]; then
      cp "$backup" /etc/kvm/pwd
      chmod 0644 /etc/kvm/pwd
    else
      rm -f /etc/kvm/pwd
    fi
  }

  reset_remove_backup() {
    rm -f "$backup" ${change_json:+"$change_json"}
  }

  if [ -f /etc/kvm/pwd ]; then
    cp /etc/kvm/pwd "$backup"
    had_pwd="true"
  fi
  trap 'reset_restore_original_pwd; reset_remove_backup' EXIT

  if [ -n "$token_b64" ]; then
    token="$(decode_b64 "$token_b64")"
    reset_auth_method="token-file"
  elif [ -n "$mint_account_b64" ]; then
    [ -n "$login_payload_b64" ] || fail "temporary reset login payload is missing"
    decode_b64 "$mint_account_b64" >/etc/kvm/pwd
    chmod 0644 /etc/kvm/pwd
    token="$(login_with_payload "$login_payload_b64")"
    reset_restore_original_pwd
    reset_auth_method="temporary-account"
  elif [ -n "$login_payload_b64" ]; then
    token="$(login_with_payload "$login_payload_b64")"
    reset_auth_method="api-password-file"
  else
    fail "--reset-api-password requires --api-password-file, --token-file, or temporary account setup"
  fi
  [ -n "$token" ] || fail "failed to acquire NanoKVM token"

  change_password_with_token "$token" "$reset_password_payload_b64"
  trap - EXIT
  reset_remove_backup

  login_with_payload "$reset_password_payload_b64" >/dev/null
  printf 'api_user=%s\n' "$api_user"
  printf 'api_password_file=%s\n' "$api_password_out"
  printf 'reset_auth_method=%s\n' "$reset_auth_method"
  printf 'reset_verified=true\n'
  print_state "reset-api-password" "true" "" "$(read_state_file "$mount_device")"
}

hid_paste() {
  local token
  local payload_file
  local chunk
  local response
  local chunks="0"
  local bytes

  require_cmd base64
  require_cmd curl
  require_cmd mktemp
  require_cmd python3
  require_cmd rm
  require_cmd wc
  [ -n "$hid_payload_b64" ] || fail "HID paste requires a payload"

  token="$(resolve_hid_token)"
  [ -n "$token" ] || fail "failed to acquire NanoKVM token"

  chunk_dir="$(mktemp -d /tmp/nanokvm-hid.XXXXXX)"
  trap 'rm -rf "$chunk_dir"' EXIT
  payload_file="$chunk_dir/payload"
  decode_b64 "$hid_payload_b64" >"$payload_file"
  bytes="$(wc -c <"$payload_file" | tr -d ' ')"
  python3 - "$payload_file" "$chunk_dir" <<'PY'
import pathlib
import sys

payload = pathlib.Path(sys.argv[1]).read_bytes()
chunk_dir = pathlib.Path(sys.argv[2])
if not payload:
    raise SystemExit("empty HID payload")
payload.decode()  # Refuse a text that is not UTF-8.
index = 0
while payload:
    # Server 2.3.6 refuses more than 1024 bytes, later servers more than 833
    # characters. "ignore" removes only a character that the cut divides.
    piece = payload[:800].decode(errors="ignore").encode()
    path = chunk_dir / f"chunk-{index:04d}"
    path.write_bytes(piece)
    print(path)
    payload = payload[len(piece):]
    index += 1
PY

  for chunk in "$chunk_dir"/chunk-*; do
    [ -f "$chunk" ] || continue
    if [ -n "$hid_layout" ]; then
      response="$(
        api_post "$token" /api/hid/paste \
          --data-urlencode content@"$chunk" \
          --data-urlencode "langue=$hid_layout"
      )"
    else
      response="$(
        api_post "$token" /api/hid/paste \
          --data-urlencode content@"$chunk"
      )"
    fi
    api_check_ok "$response" "HID paste"
    chunks=$((chunks + 1))
  done

  printf 'hid_chunks=%s\n' "$chunks"
  printf 'hid_bytes=%s\n' "$bytes"
  printf 'hid_layout=%s\n' "$hid_layout"
  print_state "hid-paste" "true" "" "$(read_state_file "$mount_device")"
}

upload_image() {
  local url
  local sha_url=""
  local dest_path
  local tmp_image
  local tmp_sha=""
  local previous_file
  local uploaded_bytes
  local mount_changed="false"
  local changed="true"

  require_data_dir
  require_cmd mktemp
  require_cmd mv
  require_cmd rm
  require_cmd wc
  [ -n "$upload_url_b64" ] || fail "--upload-url requires a URL"
  [ -n "$upload_name" ] || fail "--upload-url requires a target name"
  validate_target_image_name "$upload_name"
  url="$(decode_b64 "$upload_url_b64")"
  validate_url_scheme_remote "$url" "--upload-url"
  if [ -n "$sha512_url_b64" ]; then
    sha_url="$(decode_b64 "$sha512_url_b64")"
    validate_url_scheme_remote "$sha_url" "--sha512-url"
  fi

  dest_path="$data_dir/$upload_name"
  previous_file="$(read_state_file "$mount_device")"
  if [ "$previous_file" = "$dest_path" ]; then
    fail "refusing to replace or overwrite currently mounted image: $dest_path"
  fi
  if [ -e "$dest_path" ] && [ "$replace_existing" != "1" ]; then
    fail "image already exists; use --replace to overwrite: $dest_path"
  fi

  tmp_image="$(mktemp "$data_dir/.${upload_name}.download.XXXXXX")"
  if [ -n "$sha_url" ]; then
    tmp_sha="$(mktemp "$data_dir/.${upload_name}.sha512.XXXXXX")"
  fi
  cleanup_upload() {
    rm -f "$tmp_image"
    if [ -n "$tmp_sha" ]; then
      rm -f "$tmp_sha"
    fi
  }
  trap cleanup_upload EXIT

  download_file "$url" "$tmp_image" "image"
  if [ -n "$sha_url" ]; then
    download_file "$sha_url" "$tmp_sha" "sha512 sidecar"
    verify_sha512_file "$tmp_image" "$tmp_sha"
  fi
  uploaded_bytes="$(wc -c <"$tmp_image" | tr -d ' ')"
  mv "$tmp_image" "$dest_path"
  if [ -n "$tmp_sha" ]; then
    mv "$tmp_sha" "$dest_path.sha512"
  fi
  trap - EXIT

  if [ "$load_after_upload" = "1" ]; then
    mount_changed="$(mount_image "$dest_path")"
  fi

  printf 'uploaded_image=%s\n' "$dest_path"
  printf 'uploaded_name=%s\n' "$upload_name"
  printf 'uploaded_bytes=%s\n' "$uploaded_bytes"
  printf 'upload_url_redacted=%s\n' "$(redact_url "$url")"
  printf 'uploaded_sha512_sidecar=%s\n' "$(if [ -n "$sha_url" ]; then printf true; else printf false; fi)"
  printf 'load_after_upload=%s\n' "$load_after_upload"
  printf 'load_changed=%s\n' "$mount_changed"
  print_state "upload-url" "$changed" "$dest_path" "$previous_file"
}

delete_image() {
  local image_path
  local sidecar_deleted="false"
  local previous_file

  require_cmd rm
  image_path="$(normalize_image_path "$image_arg")"
  previous_file="$(read_state_file "$mount_device")"
  if [ "$previous_file" = "$image_path" ]; then
    fail "refusing to delete currently mounted image: $image_path"
  fi
  rm -f "$image_path"
  if [ "$delete_sidecar" = "1" ] && [ -f "$image_path.sha512" ]; then
    rm -f "$image_path.sha512"
    sidecar_deleted="true"
  fi

  printf 'deleted_image=%s\n' "$image_path"
  printf 'deleted_sidecar=%s\n' "$sidecar_deleted"
  print_state "delete" "true" "" "$previous_file"
}

case "$action" in
  status)
    print_state "status" "false" "" ""
    ;;
  check-deps)
    check_deps_for_action "$check_deps_for"
    ;;
  ensure-tools)
    ensure_tools "$image_arg"
    printf 'changed=false\n'
    ;;
  upload-url)
    upload_image
    ;;
  delete)
    delete_image
    ;;
  unload)
    previous_file="$(read_state_file "$mount_device")"
    changed="$(unload_media)"
    print_state "unload" "$changed" "" "$previous_file"
    ;;
  load)
    require_gadget
    selected_image="$(normalize_image_path "$image_arg")"
    if [ "$verify_sha512_sidecar" = "1" ]; then
      verify_sha512_sidecar "$selected_image"
    fi
    if [ -n "$image_sha512" ]; then
      check_sha512 "$selected_image" "$image_sha512" "ansible/bootstrap-iso.json on the controller"
    fi
    previous_file="$(read_state_file "$mount_device")"
    changed="$(mount_image "$selected_image")"
    print_state "load" "$changed" "$selected_image" "$previous_file"
    ;;
  hid-paste)
    hid_paste
    ;;
  mint-token)
    token="$(mint_token)"
    printf 'token_b64=%s\n' "$(printf '%s' "$token" | base64 | tr -d '\n')"
    printf 'api_user=%s\n' "$api_user"
    print_state "mint-token" "true" "" "$(read_state_file "$mount_device")"
    ;;
  reset-api-password)
    reset_api_password
    ;;
  restart-service)
    [ -x "$nanokvm_service" ] || fail "NanoKVM service script is not executable: $nanokvm_service"
    "$nanokvm_service" restart >/tmp/nanokvm-service-restart.log 2>&1 || fail "NanoKVM service restart failed; see /tmp/nanokvm-service-restart.log"
    wait_for_web || fail "NanoKVM web service did not become ready after restart"
    print_state "restart-service" "true" "" ""
    ;;
  reboot)
    print_state "reboot" "true" "" "$(read_state_file "$mount_device")"
    nohup sh -c 'sleep 1; reboot' >/dev/null 2>&1 &
    ;;
  usb-reset)
    reset_usb_gadget
    print_state "usb-reset" "true" "" "$(read_state_file "$mount_device")"
    ;;
  *)
    fail "unknown action: $action"
    ;;
esac
