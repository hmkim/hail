#!/bin/bash
# "mount" mode: the extracted VEP cache and the large LoFTEE data files stay in S3 and are
# mounted read-only on every node with Mountpoint for Amazon S3. Only the small executable
# pieces (LoFTEE plugin code, samtools shim, VEP config) are copied and verified. The LoFTEE
# SQLite file is read from the mount as well: SQLite only takes shared fcntl locks for reads, and the
# kernel serves those locally for a FUSE file system that does not implement locking (verified on
# EMR 8.1 / AL2023 with Mountpoint 1.25.0; Hail's Query-on-Batch reads it from a gcsfuse mount too).
set -euo pipefail

if [[ $# -ne 7 ]]; then
  echo "usage: $0 CACHE_PREFIX_URI LOFTEE_PREFIX_URI LOFTEE_SHA256SUMS_SHA256 IMAGE_URI AWS_REGION PROCESS_TIMEOUT_SECONDS STDERR_MAX_BYTES" >&2
  exit 2
fi

if [[ ${EUID} -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

CACHE_PREFIX_URI=$1
LOFTEE_PREFIX_URI=${2%/}/
MANIFEST_SHA256=$3
IMAGE_URI=$4
REGION=$5
PROCESS_TIMEOUT_SECONDS=$6
STDERR_MAX_BYTES=$7
VEP_ROOT=/mnt/vep_data
MP_CACHE_ROOT=/mnt/mp-cache
REGISTRY=${IMAGE_URI%%/*}
MOUNTPOINT_RPM_URL=https://s3.amazonaws.com/mountpoint-s3-release/latest/x86_64/mount-s3.rpm

case "$CACHE_PREFIX_URI" in s3://*/) ;; *) echo "cache prefix must be an s3:// URI ending in /" >&2; exit 2;; esac
case "$LOFTEE_PREFIX_URI" in s3://*/) ;; *) echo "LoFTEE prefix must be an s3:// URI ending in /" >&2; exit 2;; esac
[[ "$MANIFEST_SHA256" =~ ^[0-9a-f]{64}$ ]]
[[ "$IMAGE_URI" == *@sha256:* ]]
[[ "$REGION" =~ ^[a-z0-9-]+$ ]]
[[ "$PROCESS_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]
[[ "$STDERR_MAX_BYTES" =~ ^[1-9][0-9]*$ ]]

s3_bucket() { local p=${1#s3://}; printf '%s' "${p%%/*}"; }
s3_prefix() { local p=${1#s3://}; printf '%s' "${p#*/}"; }
CACHE_BUCKET=$(s3_bucket "$CACHE_PREFIX_URI")
CACHE_PREFIX=$(s3_prefix "$CACHE_PREFIX_URI")
LOFTEE_BUCKET=$(s3_bucket "$LOFTEE_PREFIX_URI")
LOFTEE_PREFIX=$(s3_prefix "$LOFTEE_PREFIX_URI")

if ! mountpoint -q /mnt; then
  echo "/mnt must be the profile-sized VEP volume" >&2
  exit 1
fi
if [[ -e /vep_data || -L /vep_data || -e "$VEP_ROOT" || -L "$VEP_ROOT" || -e "$MP_CACHE_ROOT" ]]; then
  echo "VEP data paths must not exist before the mount bootstrap" >&2
  exit 1
fi
install -d -o root -g root -m 0755 "$VEP_ROOT" "$VEP_ROOT/homo_sapiens" "$VEP_ROOT/loftee_mount" \
  "$VEP_ROOT/loftee" "$VEP_ROOT/loftee_data" "$VEP_ROOT/bin" /usr/local/libexec
install -d -o root -g root -m 0700 "$MP_CACHE_ROOT" "$MP_CACHE_ROOT/cache" "$MP_CACHE_ROOT/loftee"
ln -s "$VEP_ROOT" /vep_data
WORKDIR=$(mktemp -d /mnt/vep-emr-mount-bootstrap.XXXXXX)

is_private_ecr_registry() {
  [[ "$REGISTRY" == *.dkr.ecr.*.amazonaws.com || "$REGISTRY" == *.dkr.ecr.*.amazonaws.com.cn ]]
}

cleanup_registry_credentials() {
  if is_private_ecr_registry && command -v docker >/dev/null 2>&1; then
    docker logout "$REGISTRY" >/dev/null 2>&1 || true
  fi
  rm -f /root/.docker/config.json
}

cleanup() {
  local status=$?
  trap - EXIT
  cleanup_registry_credentials
  rm -rf -- "$WORKDIR"
  exit "$status"
}
trap cleanup EXIT

dnf install -y docker fuse fuse-libs
systemctl enable --now docker
curl -fsSL "$MOUNTPOINT_RPM_URL" -o "$WORKDIR/mount-s3.rpm"
dnf install -y "$WORKDIR/mount-s3.rpm"
mount-s3 --version
grep -qx 'user_allow_other' /etc/fuse.conf 2>/dev/null || echo 'user_allow_other' >> /etc/fuse.conf

# Mountpoint runs as a transient systemd unit so it outlives this bootstrap action. The
# data never changes, so metadata is cached indefinitely and object content on the volume.
mount_s3_prefix() {
  local unit=$1 bucket=$2 prefix=$3 target=$4 cache_dir=$5
  systemd-run --unit "$unit" --description "Mountpoint for S3: s3://$bucket/$prefix" \
    --property=Restart=on-failure --property=RestartSec=2 \
    mount-s3 --foreground --read-only --allow-other --region "$REGION" \
      --prefix "$prefix" --cache "$cache_dir" --metadata-ttl indefinite \
      --max-threads 32 --dir-mode 0755 --file-mode 0644 \
      "$bucket" "$target"
  local i
  for i in $(seq 1 60); do
    if mountpoint -q "$target"; then
      return 0
    fi
    sleep 1
  done
  echo "Mountpoint did not mount s3://$bucket/$prefix at $target" >&2
  systemctl status "$unit" --no-pager >&2 || true
  exit 1
}
mount_s3_prefix hail-vep-cache-mount "$CACHE_BUCKET" "$CACHE_PREFIX" "$VEP_ROOT/homo_sapiens" "$MP_CACHE_ROOT/cache"
mount_s3_prefix hail-vep-loftee-mount "$LOFTEE_BUCKET" "$LOFTEE_PREFIX" "$VEP_ROOT/loftee_mount" "$MP_CACHE_ROOT/loftee"
if [[ ! -d "$VEP_ROOT/homo_sapiens/113_GRCh38" ]]; then
  echo "mounted cache prefix does not contain homo_sapiens/113_GRCh38" >&2
  exit 1
fi

MANIFEST=$WORKDIR/SHA256SUMS
LOFTEE_ARCHIVE_NAME=loftee-v1.0.4_GRCh38.tar.gz
VEP_CONFIG_NAME=vep113-GRCh38-loftee-emr.json
SAMTOOLS_SHIM_NAME=samtools-faidx-shim
GERP_NAME=gerp_conservation_scores.homo_sapiens.GRCh38.bw
ANCESTOR_NAME=human_ancestor.fa.gz
ANCESTOR_FAI_NAME=human_ancestor.fa.gz.fai
ANCESTOR_GZI_NAME=human_ancestor.fa.gz.gzi
LOFTEE_SQL_GZ_NAME=loftee.sql.gz
LOFTEE_SQL_NAME=loftee.sql
declare -A RESOURCE_SHA256

aws s3 cp "${LOFTEE_PREFIX_URI}SHA256SUMS" "$MANIFEST" --only-show-errors
printf '%s  %s\n' "$MANIFEST_SHA256" "$MANIFEST" | sha256sum -c -
while read -r checksum filename; do
  [[ "$checksum" =~ ^[0-9a-f]{64}$ ]]
  filename=${filename#\*}
  case "$filename" in
    "$LOFTEE_ARCHIVE_NAME"|"$VEP_CONFIG_NAME"|"$SAMTOOLS_SHIM_NAME"|\
    "$GERP_NAME"|"$ANCESTOR_NAME"|"$ANCESTOR_FAI_NAME"|"$ANCESTOR_GZI_NAME"|"$LOFTEE_SQL_NAME"|"$LOFTEE_SQL_GZ_NAME") ;;
    *) echo "LoFTEE manifest contains an unexpected path: $filename" >&2; exit 1;;
  esac
  RESOURCE_SHA256["$filename"]=$checksum
done < "$MANIFEST"
for filename in \
  "$LOFTEE_ARCHIVE_NAME" "$VEP_CONFIG_NAME" "$SAMTOOLS_SHIM_NAME" \
  "$GERP_NAME" "$ANCESTOR_NAME" "$ANCESTOR_FAI_NAME" "$ANCESTOR_GZI_NAME" "$LOFTEE_SQL_NAME"
do
  [[ "${RESOURCE_SHA256[$filename]:-}" =~ ^[0-9a-f]{64}$ ]]
done

# Executable code and its command configuration are copied and verified, never run from the mount.
for filename in "$LOFTEE_ARCHIVE_NAME" "$VEP_CONFIG_NAME" "$SAMTOOLS_SHIM_NAME"; do
  aws s3 cp "${LOFTEE_PREFIX_URI}${filename}" "$WORKDIR/$filename" --only-show-errors
  printf '%s  %s\n' "${RESOURCE_SHA256[$filename]}" "$WORKDIR/$filename" | sha256sum -c -
done
if tar -tzf "$WORKDIR/$LOFTEE_ARCHIVE_NAME" | grep -Eq '(^/|(^|/)\.\.(/|$))'; then
  echo "LoFTEE plugin archive contains an unsafe path" >&2
  exit 1
fi
tar --no-same-owner --no-same-permissions -xzf "$WORKDIR/$LOFTEE_ARCHIVE_NAME" \
  -C "$VEP_ROOT/loftee" --strip-components=1
install -m 0755 "$WORKDIR/$SAMTOOLS_SHIM_NAME" "$VEP_ROOT/bin/samtools"
install -m 0644 "$WORKDIR/$VEP_CONFIG_NAME" "$VEP_ROOT/vep.json"
# The read-only data files, including the SQLite conservation file, are reached through the mount
# via symlinks in a local directory, so the container sees the same /opt/vep/loftee_data layout as
# the copy-mode profile. The SQLite file is small enough to verify through the mount.
printf '%s  %s\n' "${RESOURCE_SHA256[$LOFTEE_SQL_NAME]}" "$VEP_ROOT/loftee_mount/$LOFTEE_SQL_NAME" | sha256sum -c -
for filename in "$GERP_NAME" "$ANCESTOR_NAME" "$ANCESTOR_FAI_NAME" "$ANCESTOR_GZI_NAME" "$LOFTEE_SQL_NAME"; do
  if [[ ! -s "$VEP_ROOT/loftee_mount/$filename" ]]; then
    echo "mounted LoFTEE prefix is missing $filename" >&2
    exit 1
  fi
  ln -s "/vep_data/loftee_mount/$filename" "$VEP_ROOT/loftee_data/$filename"
done

python3.12 - "$VEP_ROOT/vep.json" "$PROCESS_TIMEOUT_SECONDS" "$STDERR_MAX_BYTES" <<'PY'
import json
import sys

path, timeout, stderr_max = sys.argv[1:]
with open(path) as f:
    config = json.load(f)
config['process_timeout_seconds'] = int(timeout)
config['stderr_max_bytes'] = int(stderr_max)
with open(path, 'w') as f:
    json.dump(config, f, sort_keys=True)
    f.write('\n')
PY
chmod -R a+rX "$VEP_ROOT/loftee" "$VEP_ROOT/loftee_data" "$VEP_ROOT/bin" "$VEP_ROOT/vep.json"

if is_private_ecr_registry; then
  aws ecr get-login-password --region "$REGION" \
    | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
fi
docker pull "$IMAGE_URI"
cleanup_registry_credentials

cat > /usr/local/libexec/vep-emr-root <<EOF
#!/bin/bash
set -euo pipefail
if [[ \$# -ne 16 \
  || "\${1:-}" != "--format" \
  || "\${2:-}" != "vcf" \
  || ( "\${3:-}" != "--json" && "\${3:-}" != "--vcf" ) \
  || "\${4:-}" != "--cache" \
  || "\${5:-}" != "--offline" \
  || "\${6:-}" != "--assembly" \
  || "\${7:-}" != "GRCh38" \
  || "\${8:-}" != "--minimal" \
  || "\${9:-}" != "--allele_number" \
  || "\${10:-}" != "--no_stats" \
  || "\${11:-}" != "--dir_plugins" \
  || "\${12:-}" != "/opt/vep/loftee" \
  || "\${13:-}" != "--plugin" \
  || "\${14:-}" != "LoF,loftee_path:/opt/vep/loftee,gerp_bigwig:/opt/vep/loftee_data/gerp_conservation_scores.homo_sapiens.GRCh38.bw,human_ancestor_fa:/opt/vep/loftee_data/human_ancestor.fa.gz,conservation_file:/opt/vep/loftee_data/loftee.sql" \
  || "\${15:-}" != "--output_file" \
  || "\${16:-}" != "STDOUT" ]]; then
  echo "arguments do not match the installed GRCh38 LoFTEE profile" >&2
  exit 2
fi
exec docker run --rm -i \\
  -v /vep_data/homo_sapiens:/opt/vep/.vep/homo_sapiens:ro \\
  -v /vep_data/loftee:/opt/vep/loftee:ro \\
  -v /vep_data/loftee_data:/opt/vep/loftee_data:ro \\
  -v /vep_data/loftee_mount:/vep_data/loftee_mount:ro \\
  -v /vep_data/bin/samtools:/usr/local/bin/samtools:ro \\
  "$IMAGE_URI" \\
  /opt/vep/src/ensembl-vep/vep "\$@"
EOF
chmod 0755 /usr/local/libexec/vep-emr-root

cat > /usr/local/bin/vep-emr <<'EOF'
#!/bin/bash
set -euo pipefail
exec sudo -n /usr/local/libexec/vep-emr-root "$@"
EOF
chmod 0755 /usr/local/bin/vep-emr
cat > /etc/sudoers.d/hail-vep <<'EOF'
hadoop ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *
yarn ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *
EOF
chmod 0440 /etc/sudoers.d/hail-vep
visudo -cf /etc/sudoers.d/hail-vep

run_smoke() {
  local user=$1
  printf '%s\n' \
    '##fileformat=VCFv4.2' \
    '##contig=<ID=chr22,length=50818468>' \
    $'#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO' \
    $'chr22\t28695729\tCHEK2_stop_gained\tC\tA\t.\tPASS\t.' \
    | sudo -u "$user" /usr/local/bin/vep-emr \
        --format vcf --json --cache --offline --assembly GRCh38 --minimal \
        --allele_number --no_stats --dir_plugins /opt/vep/loftee \
        --plugin 'LoF,loftee_path:/opt/vep/loftee,gerp_bigwig:/opt/vep/loftee_data/gerp_conservation_scores.homo_sapiens.GRCh38.bw,human_ancestor_fa:/opt/vep/loftee_data/human_ancestor.fa.gz,conservation_file:/opt/vep/loftee_data/loftee.sql' \
        --output_file STDOUT \
    | grep -q '"lof":"HC"'
}
run_smoke hadoop
run_smoke yarn

rm -rf "$WORKDIR"
test ! -e /root/.docker/config.json

echo "VEP 113 GRCh38 + LoFTEE v1.0.4 mount bootstrap complete"
