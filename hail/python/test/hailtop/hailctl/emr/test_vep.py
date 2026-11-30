import json

import pytest

from hailtop.hailctl.emr.vep import VEPProfileManifest, load_vep_profile


def profile_dict(**overrides):
    values = {
        'schema_version': 1,
        'reference_genome': 'GRCh38',
        'vep_version': '113.4',
        'loftee_version': '1.0.4_GRCh38',
        'supported_regions': ['us-east-1'],
        'image_uri': 'public.ecr.aws/example/vep@sha256:' + 'a' * 64,
        'cache_uri': 's3://example/vep/cache.tar.gz',
        'cache_sha256': 'b' * 64,
        'cache_size_bytes': 25_000_000_000,
        'base_config_uri': 's3://example/vep/base-config.json',
        'base_config_sha256': 'c' * 64,
        'loftee_resource_prefix_uri': 's3://example/vep/loftee/',
        'loftee_manifest_sha256': 'd' * 64,
        'loftee_size_bytes': 14_000_000_000,
        'storage_size_gb': 200,
        'recommended_core_instance_type': 'r5.2xlarge',
        'executor_cores': 1,
        'process_timeout_seconds': 600,
        'stderr_max_bytes': 1_048_576,
    }
    values.update(overrides)
    return values


def test_profile_parses_and_builds_bootstrap_args(tmp_path):
    path = tmp_path / 'vep.json'
    path.write_text(json.dumps(profile_dict()))
    profile = load_vep_profile(str(path))
    assert profile.reference_genome == 'GRCh38'
    base_args = profile.base_bootstrap_args('us-east-1')
    assert base_args[2] == '25000000000'
    assert base_args[-3:] == ['us-east-1', '600', '1048576']
    assert profile.loftee_bootstrap_args()[3] == '14000000000'
    assert profile.loftee_bootstrap_args()[-2:] == ['600', '1048576']
    assert profile.loftee_bootstrap_args()[0] == 's3://example/vep/loftee'


def mount_profile_dict(**overrides):
    values = profile_dict(mode='mount', cache_uri='s3://example/vep/mount/homo_sapiens/')
    del values['cache_sha256']
    del values['cache_size_bytes']
    values.update(overrides)
    return values


def test_profile_defaults_to_copy_mode():
    profile = VEPProfileManifest.from_dict(profile_dict())
    assert profile.mode == 'copy'


def test_mount_profile_parses_and_builds_mount_bootstrap_args():
    profile = VEPProfileManifest.from_dict(mount_profile_dict())
    assert profile.mode == 'mount'
    assert profile.cache_sha256 is None and profile.cache_size_bytes is None
    assert profile.mount_bootstrap_args('us-east-1') == [
        's3://example/vep/mount/homo_sapiens/',
        's3://example/vep/loftee/',
        'd' * 64,
        'public.ecr.aws/example/vep@sha256:' + 'a' * 64,
        'us-east-1',
        '600',
        '1048576',
    ]
    # A copy-mode digest is still validated when present.
    with pytest.raises(ValueError, match='cache_sha256'):
        VEPProfileManifest.from_dict(mount_profile_dict(cache_sha256='bad'))


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'mode': 'stream'}, "mode must be 'copy' or 'mount'"),
        ({'mode': 'copy'}, 'cache_sha256, cache_size_bytes'),
        ({'cache_uri': 's3://example/vep/mount/homo_sapiens'}, "ending in '/'"),
    ],
)
def test_mount_profile_rejects_invalid_values(overrides, message):
    with pytest.raises(ValueError, match=message):
        VEPProfileManifest.from_dict(mount_profile_dict(**overrides))


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'schema_version': 2}, 'schema_version'),
        ({'reference_genome': 'GRCh37'}, 'only GRCh38'),
        ({'supported_regions': []}, 'supported_regions'),
        ({'supported_regions': ['us-east-1', 'us-east-1']}, 'supported_regions'),
        ({'supported_regions': ['xx-fake-1']}, 'unknown AWS region'),
        ({'supported_regions': [123]}, 'non-empty string'),
        ({'image_uri': 'example/vep:latest'}, 'immutable sha256'),
        ({'image_uri': 123}, 'immutable sha256'),
        ({'cache_uri': 'https://example/cache'}, 's3://'),
        ({'cache_sha256': 'bad'}, 'SHA256'),
        ({'cache_size_bytes': 0}, 'positive integer'),
        ({'cache_size_bytes': True}, 'positive integer'),
        ({'loftee_size_bytes': 0}, 'positive integer'),
        ({'storage_size_gb': 99}, 'at least 100'),
        ({'executor_cores': 0}, 'positive integer'),
        ({'executor_cores': True}, 'positive integer'),
        ({'process_timeout_seconds': 0}, 'positive integer'),
        ({'stderr_max_bytes': 0}, 'positive integer'),
        ({'recommended_core_instance_type': 'invalid'}, 'EC2 instance type'),
        ({'recommended_core_instance_type': 123}, 'EC2 instance type'),
    ],
)
def test_profile_rejects_invalid_values(overrides, message):
    with pytest.raises(ValueError, match=message):
        VEPProfileManifest.from_dict(profile_dict(**overrides))


def test_profile_rejects_missing_and_unknown_fields():
    missing = profile_dict()
    del missing['cache_uri']
    with pytest.raises(ValueError, match='missing field'):
        VEPProfileManifest.from_dict(missing)
    with pytest.raises(ValueError, match='unknown field'):
        VEPProfileManifest.from_dict(profile_dict(extra='value'))


def test_profile_rejects_unsupported_region():
    profile = VEPProfileManifest.from_dict(profile_dict())
    with pytest.raises(ValueError, match='does not support region'):
        profile.validate_region('ap-northeast-2')


def test_profile_warns_for_cross_region_s3_and_private_ecr():
    profile = VEPProfileManifest.from_dict(
        profile_dict(
            image_uri='123456789012.dkr.ecr.us-west-2.amazonaws.com/vep@sha256:' + 'a' * 64,
        )
    )
    warnings = profile.region_warnings('us-east-1', lambda _: 'us-west-2')
    assert len(warnings) == 2
    assert any('image registry is in us-west-2' in warning for warning in warnings)
    assert any('cross-region transfer charges may apply' in warning for warning in warnings)
    assert any('cache_uri, base_config_uri, loftee_resource_prefix_uri' in warning for warning in warnings)


def test_profile_has_no_region_warning_for_local_s3_and_public_ecr():
    profile = VEPProfileManifest.from_dict(profile_dict())
    assert profile.region_warnings('us-east-1', lambda _: 'us-east-1') == []


def test_profile_warns_when_s3_region_cannot_be_verified():
    profile = VEPProfileManifest.from_dict(profile_dict())

    def fail(_):
        raise RuntimeError('access denied')

    warnings = profile.region_warnings('us-east-1', fail)
    assert warnings == ["could not verify the region of S3 bucket 'example': access denied"]
