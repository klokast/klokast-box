#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  build-alpine-seed.sh \
    [--arch x86_64] \
    [--iso-url URL | --iso-file /path/to/alpine-standard.iso] \
    [--output-dir /path/to/output]

Build a versioned Alpine diskless seed bundle for Ansible playbook 12. The role
diskless-seed-source holds the version and the SHA-512 of the ISO. The script
refuses another ISO, also with --iso-url and --iso-file.

The output tarball contains:
  - boot/vmlinuz-lts
  - boot/initramfs-lts
  - boot/modloop-lts
  - apks/<arch>/

This is the payload needed by Alpine to boot.
EOF
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || {
    printf 'Missing required command: %s\n' "$1" >&2
    exit 1
  }
}

arch='x86_64'
iso_url=''
iso_file=''
output_dir=''

while [ "$#" -gt 0 ]; do
  case "$1" in
    --arch)
      arch="${2:?missing value for --arch}"
      shift 2
      ;;
    --iso-url)
      iso_url="${2:?missing value for --iso-url}"
      shift 2
      ;;
    --iso-file)
      iso_file="${2:?missing value for --iso-file}"
      shift 2
      ;;
    --output-dir)
      output_dir="${2:?missing value for --output-dir}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ -n "$iso_url" ] && [ -n "$iso_file" ]; then
  printf 'Use either --iso-url or --iso-file, not both\n' >&2
  exit 1
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
pins="${script_dir}/../../ansible/roles/diskless-seed-source/defaults/main.yml"
release="$(sed -n 's/^alpine_diskless_seed_release: "\([0-9.]*\)"$/\1/p' "$pins")"
iso_sha512="$(sed -n 's/^alpine_diskless_seed_iso_sha512: "\([0-9a-f]\{128\}\)"$/\1/p' "$pins")"
if [ -z "$release" ] || [ -z "$iso_sha512" ]; then
  printf 'No Alpine ISO version and SHA-512 in %s\n' "$pins" >&2
  exit 1
fi
output_dir="${output_dir:-${script_dir}/../artifacts/alpine-seed}"
mkdir -p "$output_dir"

if [ -z "$iso_url" ] && [ -z "$iso_file" ]; then
  minor="${release%.*}"
  mirror="${ALPINE_MIRROR:-$(cat /etc/klokast-alpine-mirror)}"
  case "$mirror" in https://*/alpine) ;; *) printf 'Invalid or missing controller Alpine mirror\n' >&2; exit 1 ;; esac
  iso_url="${mirror}/v${minor}/releases/${arch}/alpine-standard-${release}-${arch}.iso"
fi

require_cmd curl
require_cmd tar
require_cmd sha512sum
require_cmd xorriso

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/alpine-seed.XXXXXX")"
trap 'rm -rf "$work_dir"' EXIT

if [ -n "$iso_file" ]; then
  [ -r "$iso_file" ] || {
    printf 'ISO file is not readable: %s\n' "$iso_file" >&2
    exit 1
  }
  iso_path="$iso_file"
else
  iso_path="${work_dir}/alpine-standard-${release}-${arch}.iso"
  curl --noproxy '*' --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 900 -fL "$iso_url" -o "$iso_path"
fi

printf '%s  %s\n' "$iso_sha512" "$iso_path" | sha512sum -c - >&2 || {
  printf 'The Alpine ISO %s does not have the SHA-512 that %s pins\n' "${iso_url:-$iso_file}" "$pins" >&2
  exit 1
}

extract_dir="${work_dir}/seed"
mkdir -p "${extract_dir}/boot" "${extract_dir}/apks/${arch}"

xorriso -osirrox on -indev "$iso_path" -extract /boot/vmlinuz-lts "${extract_dir}/boot/vmlinuz-lts" >/dev/null 2>&1
xorriso -osirrox on -indev "$iso_path" -extract /boot/initramfs-lts "${extract_dir}/boot/initramfs-lts" >/dev/null 2>&1
xorriso -osirrox on -indev "$iso_path" -extract /boot/modloop-lts "${extract_dir}/boot/modloop-lts" >/dev/null 2>&1
xorriso -osirrox on -indev "$iso_path" -extract "/apks/${arch}" "${extract_dir}/apks/${arch}" >/dev/null 2>&1

for path in \
  "${extract_dir}/boot/vmlinuz-lts" \
  "${extract_dir}/boot/initramfs-lts" \
  "${extract_dir}/boot/modloop-lts" \
  "${extract_dir}/apks/${arch}/APKINDEX.tar.gz"
do
  [ -e "$path" ] || {
    printf 'Missing expected extracted path: %s\n' "$path" >&2
    exit 1
  }
done

tarball="${output_dir}/alpine-standard-${release}-${arch}.tar.gz"
tar -C "${extract_dir}" -czf "$tarball" .
(
  cd "$output_dir"
  sha512sum "alpine-standard-${release}-${arch}.tar.gz" >"alpine-standard-${release}-${arch}.tar.gz.sha512"
)

printf 'Built %s\n' "$tarball"
