import json
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from hailtop.hailctl.emr import emr
from hailtop.hailctl.emr.cli import app

WHEEL = 's3://my-bucket/wheels/hail-0.2.140-py3-none-any.whl'
runner = CliRunner()


@pytest.fixture
def aws(monkeypatch):
    client = Mock()
    client.run_job_flow.return_value = {'JobFlowId': 'j-ABC123'}
    upload = Mock()
    monkeypatch.setattr(emr, 'emr_client', lambda region: client)
    monkeypatch.setattr(emr, 'upload_to_s3', upload)
    monkeypatch.setattr(emr, 's3_bucket_region', lambda bucket: 'us-east-1')
    return client, upload


def test_dry_run_prints_request_and_does_not_call_aws(aws):
    client, upload = aws
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--dry-run'])
    assert res.exit_code == 0, res.output
    request = json.loads(res.stdout)
    assert request['ReleaseLabel'] == 'emr-spark-8.2.0'
    assert request['ServiceRole'] == 'EMR_DefaultRole'
    assert request['JobFlowRole'] == 'EMR_EC2_DefaultRole'
    assert request['AutoTerminationPolicy'] == {'IdleTimeout': 3600}
    assert request['BootstrapActions'][0]['ScriptBootstrapAction']['Args'] == [WHEEL]
    assert request['BootstrapActions'][0]['ScriptBootstrapAction']['Path'].startswith(
        's3://my-bucket/wheels/bootstrap/install-hail-emr-'
    )
    client.run_job_flow.assert_not_called()
    upload.assert_not_called()


def test_start_uploads_bootstrap_then_creates_cluster(aws):
    client, upload = aws
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '-w', '3'])
    assert res.exit_code == 0, res.output
    assert 'Started cluster j-ABC123.' in res.stdout
    upload.assert_called_once()
    kwargs = client.run_job_flow.call_args.kwargs
    assert kwargs['Instances']['InstanceGroups'][1]['InstanceCount'] == 3
    assert upload.call_args.args[0] == kwargs['BootstrapActions'][0]['ScriptBootstrapAction']['Path']


def test_s3a_and_hail_cloud_configuration(aws):
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--dry-run'])
    configs = {c['Classification']: c for c in json.loads(res.stdout)['Configurations']}
    assert configs['core-site']['Properties']['fs.s3a.committer.name'] == 'magicv2'
    assert configs['spark-defaults']['Properties']['spark.executorEnv.HAIL_CLOUD'] == 'aws'


def test_no_hail_cloud_leaves_hail_cloud_unset(aws):
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--no-hail-cloud', '--dry-run'])
    assert res.exit_code == 0, res.output
    request = json.loads(res.stdout)
    assert 'HAIL_CLOUD' not in res.stdout
    assert request['BootstrapActions'][0]['ScriptBootstrapAction']['Args'] == [WHEEL, '--no-hail-cloud']
    configs = {c['Classification']: c for c in request['Configurations']}
    assert configs['core-site']['Properties']['fs.s3a.committer.name'] == 'magicv2'
    assert configs['spark-env']['Configurations'][0]['Properties']['PYSPARK_PYTHON'] == '/usr/bin/python3.12'


def test_hail_cloud_is_set_by_default(aws):
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--dry-run'])
    configs = {c['Classification']: c for c in json.loads(res.stdout)['Configurations']}
    assert configs['spark-defaults']['Properties']['spark.yarn.appMasterEnv.HAIL_CLOUD'] == 'aws'
    assert configs['spark-env']['Configurations'][0]['Properties']['HAIL_CLOUD'] == 'aws'


def test_extra_classpath_keeps_emr_defaults(aws):
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--dry-run'])
    props = {c['Classification']: c for c in json.loads(res.stdout)['Configurations']}['spark-defaults']['Properties']
    for key in ['spark.driver.extraClassPath', 'spark.executor.extraClassPath']:
        entries = props[key].split(':')
        assert entries[0] == '/usr/lib/hail/hail-all-spark.jar'
        assert '/usr/share/aws/glue-openlineage-spark/lib/*' in entries
        assert len(key) + len(props[key]) <= 1024  # EMR configuration property limit


def test_optional_network_options(aws):
    res = runner.invoke(
        app,
        [
            'start',
            'c',
            '--wheel',
            WHEEL,
            '--subnet-id',
            'subnet-1',
            '--service-access-security-group',
            'sg-1',
            '--dry-run',
        ],
    )
    instances = json.loads(res.stdout)['Instances']
    assert instances['Ec2SubnetId'] == 'subnet-1'
    assert instances['ServiceAccessSecurityGroup'] == 'sg-1'
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--dry-run'])
    assert 'Ec2SubnetId' not in json.loads(res.stdout)['Instances']


def test_custom_service_role_and_instance_profile(aws):
    client, _ = aws
    res = runner.invoke(
        app,
        [
            'start',
            'c',
            '--wheel',
            WHEEL,
            '--service-role',
            'HailWorkshopEMRServiceRole',
            '--instance-profile',
            'HailWorkshopEMRInstanceProfile',
        ],
    )
    assert res.exit_code == 0, res.output
    kwargs = client.run_job_flow.call_args.kwargs
    assert kwargs['ServiceRole'] == 'HailWorkshopEMRServiceRole'
    assert kwargs['JobFlowRole'] == 'HailWorkshopEMRInstanceProfile'


@pytest.mark.parametrize('option', ['--service-role', '--instance-profile'])
def test_rejects_empty_role_names(aws, option):
    client, upload = aws
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, option, ' ', '--dry-run'])
    assert res.exit_code != 0
    assert 'must not be empty' in res.output
    client.run_job_flow.assert_not_called()
    upload.assert_not_called()


@pytest.mark.parametrize('wheel', ['gs://b/hail-1.whl', 's3://b/other.whl', 'hail-1.whl', 's3:///hail-1.whl'])
def test_rejects_bad_wheel(aws, wheel):
    res = runner.invoke(app, ['start', 'c', '--wheel', wheel, '--dry-run'])
    assert res.exit_code != 0


@pytest.mark.parametrize('timeout', ['59', '604801'])
def test_rejects_bad_idle_timeout(aws, timeout):
    res = runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--idle-timeout', timeout, '--dry-run'])
    assert res.exit_code != 0


def write_vep_profile(tmp_path, **overrides):
    profile = {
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
    profile.update(overrides)
    path = tmp_path / 'vep.json'
    path.write_text(json.dumps(profile))
    return str(path)


def test_vep_adds_bootstraps_storage_and_environment(aws, tmp_path):
    client, upload = aws
    profile = write_vep_profile(tmp_path)
    res = runner.invoke(
        app, ['start', 'c', '--wheel', WHEEL, '--region', 'us-east-1', '--vep', 'GRCh38', '--vep-manifest', profile]
    )
    assert res.exit_code == 0, res.output
    request = client.run_job_flow.call_args.kwargs
    assert [a['Name'] for a in request['BootstrapActions']] == [
        'install-hail',
        'install-vep-grch38',
        'install-loftee-grch38',
    ]
    groups = request['Instances']['InstanceGroups']
    assert groups[1]['InstanceType'] == 'r5.2xlarge'
    for group in groups:
        assert group['EbsConfiguration']['EbsBlockDeviceConfigs'][0]['VolumeSpecification']['SizeInGB'] == 200
    configs = {c['Classification']: c for c in request['Configurations']}
    assert configs['spark-defaults']['Properties']['spark.executorEnv.VEP_CONFIG_URI'] == 'file:///vep_data/vep.json'
    export = configs['spark-env']['Configurations'][0]['Properties']
    assert export['VEP_CONFIG_URI'] == 'file:///vep_data/vep.json'
    uploaded = {call.args[0] for call in upload.call_args_list}
    assert {a['ScriptBootstrapAction']['Path'] for a in request['BootstrapActions']} == uploaded


def test_vep_mount_mode_uses_single_mount_bootstrap(aws, tmp_path):
    client, upload = aws
    profile = write_vep_profile(
        tmp_path, mode='mount', cache_uri='s3://example/vep/mount/homo_sapiens/', storage_size_gb=100
    )
    res = runner.invoke(
        app, ['start', 'c', '--wheel', WHEEL, '--region', 'us-east-1', '--vep', 'GRCh38', '--vep-manifest', profile]
    )
    assert res.exit_code == 0, res.output
    request = client.run_job_flow.call_args.kwargs
    actions = request['BootstrapActions']
    assert [a['Name'] for a in actions] == ['install-hail', 'install-vep-grch38-mount']
    assert actions[1]['ScriptBootstrapAction']['Path'].startswith(
        's3://my-bucket/wheels/bootstrap/install-vep-emr-mount-'
    )
    assert actions[1]['ScriptBootstrapAction']['Args'] == [
        's3://example/vep/mount/homo_sapiens/',
        's3://example/vep/loftee/',
        'd' * 64,
        'public.ecr.aws/example/vep@sha256:' + 'a' * 64,
        'us-east-1',
        '600',
        '1048576',
    ]
    for group in request['Instances']['InstanceGroups']:
        assert group['EbsConfiguration']['EbsBlockDeviceConfigs'][0]['VolumeSpecification']['SizeInGB'] == 100
    configs = {c['Classification']: c for c in request['Configurations']}
    assert configs['spark-defaults']['Properties']['spark.executorEnv.VEP_CONFIG_URI'] == 'file:///vep_data/vep.json'
    uploaded = {call.args[0] for call in upload.call_args_list}
    assert {a['ScriptBootstrapAction']['Path'] for a in actions} == uploaded


def test_vep_explicit_worker_instance_type_is_kept(aws, tmp_path):
    profile = write_vep_profile(tmp_path)
    res = runner.invoke(
        app,
        [
            'start',
            'c',
            '--wheel',
            WHEEL,
            '--region',
            'us-east-1',
            '--vep',
            'GRCh38',
            '--vep-manifest',
            profile,
            '--worker-instance-type',
            'r5.4xlarge',
            '--dry-run',
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)['Instances']['InstanceGroups'][1]['InstanceType'] == 'r5.4xlarge'


def test_vep_requires_manifest_and_supported_region(aws, tmp_path):
    assert (
        runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--region', 'us-east-1', '--vep', 'GRCh38']).exit_code != 0
    )
    assert runner.invoke(app, ['start', 'c', '--wheel', WHEEL, '--vep-manifest', 'x.json']).exit_code != 0
    profile = write_vep_profile(tmp_path)
    res = runner.invoke(
        app, ['start', 'c', '--wheel', WHEEL, '--region', 'eu-west-1', '--vep', 'GRCh38', '--vep-manifest', profile]
    )
    assert res.exit_code != 0
    res = runner.invoke(
        app, ['start', 'c', '--wheel', WHEEL, '--region', 'us-east-1', '--vep', 'GRCh37', '--vep-manifest', profile]
    )
    assert res.exit_code != 0


def test_s3_bucket_region():
    client = Mock()
    for location, expected in [
        (None, 'us-east-1'),
        ('', 'us-east-1'),
        ('EU', 'eu-west-1'),
        ('ap-northeast-2', 'ap-northeast-2'),
    ]:
        client.get_bucket_location.return_value = {'LocationConstraint': location}
        assert emr.s3_bucket_region('b', client) == expected


def test_stop_and_list(aws):
    client, _ = aws
    assert runner.invoke(app, ['stop', 'j-1']).exit_code == 0
    client.terminate_job_flows.assert_called_once_with(JobFlowIds=['j-1'])
    client.get_paginator.return_value.paginate.return_value = [
        {'Clusters': [{'Id': 'j-1', 'Status': {'State': 'WAITING'}, 'Name': 'c'}]}
    ]
    res = runner.invoke(app, ['list'])
    assert res.stdout == 'j-1\tWAITING\tc\n'


def test_missing_region_is_a_user_facing_error(monkeypatch):
    import boto3

    monkeypatch.setattr(boto3.session.Session, 'region_name', None, raising=False)
    with pytest.raises(Exception, match='Could not determine the AWS region'):
        emr.emr_client(None)
