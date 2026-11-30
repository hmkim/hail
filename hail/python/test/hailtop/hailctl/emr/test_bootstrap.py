import subprocess
import sys
import zipfile
from importlib import resources


def test_bootstrap_rejects_invalid_wheel_filename_before_installing():
    script = resources.files('hailtop.hailctl.emr').joinpath('resources/install-hail-emr.sh')
    result = subprocess.run(
        ['bash', str(script), 's3://bucket/not-hail.whl'], check=False, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert 'does not end in a valid Hail wheel filename' in result.stderr


def _requirements_filter_program() -> str:
    script = resources.files('hailtop.hailctl.emr').joinpath('resources/install-hail-emr.sh').read_text()
    start = script.index("<<'EOF'\n") + len("<<'EOF'\n")
    return script[start : script.index('\nEOF\n', start)]


def test_bootstrap_installs_hail_without_downloading_pyspark(tmp_path):
    path = resources.files('hailtop.hailctl.emr').joinpath('resources/install-hail-emr.sh')
    script = path.read_text()
    assert 'pip install --no-deps "${wheel_path}"' in script
    assert 'pip install -r "${requirements_path}"' in script
    subprocess.run(['bash', '-n', str(path)], check=True)

    wheel = tmp_path / 'hail-0.2.140-py3-none-any.whl'
    metadata = '\n'.join([
        'Metadata-Version: 2.1',
        'Name: hail',
        'Version: 0.2.140',
        'Requires-Dist: numpy<3',
        'Requires-Dist: pyspark<4.2,>=4.1.2',
        'Requires-Dist: PySpark_Extra>=1',
        'Requires-Dist: scipy>1.2; python_version >= "3.10"',
        'Requires-Dist: pytest; extra == "dev"',
        '',
    ])
    with zipfile.ZipFile(wheel, 'w') as zf:
        zf.writestr('hail-0.2.140.dist-info/METADATA', metadata)

    result = subprocess.run(
        [sys.executable, '-', str(wheel)],
        input=_requirements_filter_program(),
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == ['numpy<3', 'PySpark_Extra>=1', 'scipy>1.2; python_version >= "3.10"']


def test_bootstrap_retries_dnf_while_rpm_lock_is_busy(tmp_path):
    script = resources.files('hailtop.hailctl.emr').joinpath('resources/install-hail-emr.sh').read_text()
    assert 'dnf_install gcc-c++ openblas-devel lapack-devel python3.12 python3.12-pip' in script
    assert script.count('sudo dnf install') == 1

    # Run only the dnf_install function with a fake sudo that fails twice, then succeeds.
    start = script.index('dnf_install() {')
    function = script[start : script.index('\n}\n', start) + 3]
    counter = tmp_path / 'calls'
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    (fake_bin / 'sudo').write_text(
        f'#!/bin/bash\nn=$(cat {counter} 2>/dev/null || echo 0); echo $((n+1)) > {counter}; [[ $n -ge 2 ]]\n'
    )
    (fake_bin / 'sudo').chmod(0o755)
    (fake_bin / 'sleep').write_text('#!/bin/bash\nexit 0\n')
    (fake_bin / 'sleep').chmod(0o755)
    result = subprocess.run(
        ['bash', '-c', f'set -euo pipefail\n{function}\ndnf_install pkg'],
        env={'PATH': f'{fake_bin}:/usr/bin:/bin'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert counter.read_text().strip() == '3'
    assert result.stderr.count('retrying in 10 s') == 2


def test_vep_bootstraps_use_only_scoped_docker_wrapper():
    base = resources.files('hailtop.hailctl.emr').joinpath('resources/install-vep-emr.sh').read_text()
    loftee = resources.files('hailtop.hailctl.emr').joinpath('resources/install-loftee-emr.sh').read_text()
    combined = base + loftee

    assert 'usermod -aG docker' not in combined
    assert 'chmod 666' not in combined
    assert 'chmod 777' not in combined
    assert 'hadoop ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *' in combined
    assert 'yarn ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *' in combined
    assert 'exec sudo -n /usr/local/libexec/vep-emr-root "$@"' in combined
    assert ':ro' in base
    assert ':ro' in loftee
    assert 'cleanup_registry_credentials' in base
    assert 'trap cleanup EXIT' in base
    assert 'docker logout' in base
    assert 'rm -f /root/.docker/config.json' in base


def test_vep_bootstraps_inject_process_controls_and_have_valid_shell_syntax():
    contents = {}
    for name in ['install-vep-emr.sh', 'install-loftee-emr.sh']:
        script = resources.files('hailtop.hailctl.emr').joinpath(f'resources/{name}')
        content = script.read_text()
        contents[name] = content
        assert "config['process_timeout_seconds'] = int(timeout)" in content
        assert "config['stderr_max_bytes'] = int(stderr_max)" in content
        assert 'VEP_ROOT=/mnt/vep_data' in content
        assert 'mountpoint -q /mnt' in content
        assert 'tar --no-same-owner --no-same-permissions' in content
        subprocess.run(['bash', '-n', str(script)], check=True)

    base = contents['install-vep-emr.sh']
    loftee = contents['install-loftee-emr.sh']
    assert 'mktemp -d /mnt/vep-emr-bootstrap.XXXXXX' in base
    assert 'CACHE_ARCHIVE=${WORKDIR}/vep-cache.tar.gz' in base
    assert 'aws s3 cp "$CACHE_URI" "$CACHE_ARCHIVE" --only-show-errors' in base
    assert 'ACTUAL_CACHE_SIZE=$(stat -c' in base
    assert 'printf \'%s  %s\\n\' "$CACHE_SHA256" "$CACHE_ARCHIVE" | sha256sum -c -' in base
    assert "member_path.parts[0] != 'homo_sapiens'" in base
    assert 'member.issym()' in base
    assert 'tar --no-same-owner --no-same-permissions -xzf "$CACHE_ARCHIVE"' in base
    assert 'stream_verify_sha256' not in base
    assert base.index('sha256sum -c -') < base.index('tar --no-same-owner --no-same-permissions -xzf "$CACHE_ARCHIVE"')
    assert 'arguments do not match the installed GRCh38 VEP profile' in base
    assert 'mktemp -d /mnt/loftee-emr-bootstrap.XXXXXX' in loftee
    assert 'WORKDIR=/mnt1/' not in loftee
    assert 'LOFTEE_ARCHIVE_NAME=loftee-v1.0.4_GRCh38.tar.gz' in loftee
    # A shared manifest may also list the uncompressed SQLite file used by mount mode.
    assert '"$LOFTEE_SQL_NAME"|"$LOFTEE_SQL_PLAIN_NAME") ;;' in loftee
    assert 'aws s3 cp "$PREFIX/$LOFTEE_SQL_PLAIN_NAME"' not in loftee
    assert '"$LOFTEE_ARCHIVE_NAME" "$VEP_CONFIG_NAME" "$SAMTOOLS_SHIM_NAME"' in loftee
    assert 'sha256sum -c -' in loftee
    assert 'aws s3 cp "$PREFIX/$GERP_NAME" - --only-show-errors' in loftee
    assert '| stream_verify_sha256 "${RESOURCE_SHA256[$GERP_NAME]}" "$SIZE_LOG"' in loftee
    assert 'ACTUAL_LOFTEE_SIZE=$(awk' in loftee
    assert 'LoFTEE resource size mismatch' in loftee
    assert 'arguments do not match the installed GRCh38 LoFTEE profile' in loftee
    assert 'aws s3 cp "$PREFIX/$ANCESTOR_NAME" - --only-show-errors' in loftee
    assert 'cp -a /vep_data' not in loftee
    assert 'rm -rf /vep_data' not in loftee
    assert 'ln -sfn /mnt/vep_data /vep_data' not in loftee
    assert 'readlink -f /vep_data' in loftee


def test_vep_mount_bootstrap_mounts_read_only_and_copies_only_verified_code():
    script = resources.files('hailtop.hailctl.emr').joinpath('resources/install-vep-emr-mount.sh')
    content = script.read_text()
    subprocess.run(['bash', '-n', str(script)], check=True)

    assert 'if [[ $# -ne 7 ]]; then' in content
    assert 'mountpoint -q /mnt' in content
    assert 'VEP_ROOT=/mnt/vep_data' in content
    assert "config['process_timeout_seconds'] = int(timeout)" in content
    assert "config['stderr_max_bytes'] = int(stderr_max)" in content
    # Both prefixes are mounted read-only with Mountpoint and never written.
    assert 'mount-s3 --foreground --read-only --allow-other' in content
    assert '--metadata-ttl indefinite' in content
    assert content.count('mount_s3_prefix hail-vep-') == 2
    assert 'aws s3 sync' not in content
    # Large data is not downloaded; only code and config are copied after checksum verification.
    assert 'aws s3 cp "${LOFTEE_PREFIX_URI}SHA256SUMS"' in content
    assert 'printf \'%s  %s\\n\' "$MANIFEST_SHA256" "$MANIFEST" | sha256sum -c -' in content
    assert 'for filename in "$LOFTEE_ARCHIVE_NAME" "$VEP_CONFIG_NAME" "$SAMTOOLS_SHIM_NAME"; do' in content
    assert 'aws s3 cp "${LOFTEE_PREFIX_URI}${GERP_NAME}"' not in content
    assert 'stream_verify_sha256' not in content
    assert 'tar --no-same-owner --no-same-permissions -xzf "$WORKDIR/$LOFTEE_ARCHIVE_NAME"' in content
    # The SQLite conservation file is read from the mount (shared fcntl locks are served by the kernel)
    # after its checksum is verified; it is not downloaded or decompressed.
    assert 'LOFTEE_SQL_NAME=loftee.sql\n' in content
    assert 'gzip -dc' not in content
    assert (
        '"${RESOURCE_SHA256[$LOFTEE_SQL_NAME]}" "$VEP_ROOT/loftee_mount/$LOFTEE_SQL_NAME" | sha256sum -c -' in content
    )
    assert '"$ANCESTOR_GZI_NAME" "$LOFTEE_SQL_NAME"; do' in content
    assert 'ln -s "/vep_data/loftee_mount/$filename" "$VEP_ROOT/loftee_data/$filename"' in content
    # Same scoped wrapper and sudoers rules as copy mode; the container sees the same paths.
    assert 'usermod -aG docker' not in content
    assert 'chmod 666' not in content and 'chmod 777' not in content
    assert 'hadoop ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *' in content
    assert 'yarn ALL=(root) NOPASSWD: /usr/local/libexec/vep-emr-root *' in content
    assert 'exec sudo -n /usr/local/libexec/vep-emr-root "$@"' in content
    assert '-v /vep_data/loftee_mount:/vep_data/loftee_mount:ro' in content
    assert 'arguments do not match the installed GRCh38 LoFTEE profile' in content
    assert 'cleanup_registry_credentials' in content and 'trap cleanup EXIT' in content
