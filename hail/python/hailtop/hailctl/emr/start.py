import copy
import hashlib
import importlib.resources as ir
import json
import os
import sys
from typing import Optional
from urllib.parse import urlparse

import typer

from . import emr
from .vep import VEPProfileManifest, load_vep_profile

# v1 supports exactly one EMR release.
EMR_RELEASE_LABEL = 'emr-spark-8.2.0'
EMR_PYTHON = '/usr/bin/python3.12'
HAIL_JAR_PATH = '/usr/lib/hail/hail-all-spark.jar'
OFF_HEAP_MEMORY_PER_CORE_MB = 1024
VEP_CONFIG_URI = 'file:///vep_data/vep.json'
DEFAULT_INSTANCE_TYPE = 'm5.xlarge'
DEFAULT_SERVICE_ROLE = 'EMR_DefaultRole'
DEFAULT_INSTANCE_PROFILE = 'EMR_EC2_DefaultRole'

# EMR's own spark-defaults put these on the driver and executor classpath. Setting
# spark.{driver,executor}.extraClassPath through a configuration replaces that value, so the
# Hail JAR is put first and EMR's entries are kept. Without them, features EMR turns on by
# default fail at SparkContext start, for example the Glue OpenLineage listener on
# emr-spark-8.2.0 (ClassNotFoundException: io.openlineage.spark.agent.OpenLineageSparkListener).
# Entries for components that are not installed are harmless.
EMR_DEFAULT_EXTRA_CLASSPATH = [
    '/usr/lib/hadoop-lzo/lib/*',
    '/usr/lib/hadoop/hadoop-aws.jar',
    '/usr/share/aws/aws-java-sdk/*',
    '/usr/share/aws/aws-java-sdk-v2/*',
    '/usr/share/aws/glue-openlineage-spark/lib/*',
    '/usr/share/aws/emr/goodies/lib/emr-spark-goodies.jar',
    '/usr/share/aws/dq/lib/*',
    '/usr/share/aws/connectors/lib/*',
    '/usr/share/aws/emr/security/conf',
    '/usr/share/aws/emr/security/lib/*',
    '/usr/share/aws/redshift/jdbc/*',
    '/usr/share/aws/redshift/spark-redshift/lib/*',
    '/usr/share/aws/kinesis/spark-sql-kinesis/lib/*',
    '/usr/share/aws/hmclient/lib/aws-glue-datacatalog-spark-client.jar',
    '/usr/share/java/Hive-JSON-Serde/hive-openx-serde.jar',
]
# EMR also lists each entry again under /docker for Docker-on-YARN containers. Those copies are
# left out because EMR limits each configuration property to 1024 characters.
EXTRA_CLASSPATH = ':'.join([HAIL_JAR_PATH, *EMR_DEFAULT_EXTRA_CLASSPATH])

S3A_FILESYSTEM_CLASS = 'org.apache.hadoop.fs.s3a.S3AFileSystem'
S3A_CORE_SITE_PROPERTIES = {
    'fs.s3.impl': S3A_FILESYSTEM_CLASS,
    'fs.s3n.impl': S3A_FILESYSTEM_CLASS,
    'fs.s3a.impl': S3A_FILESYSTEM_CLASS,
    'mapreduce.outputcommitter.factory.scheme.s3a': 'org.apache.hadoop.fs.s3a.commit.S3ACommitterFactory',
    'fs.s3a.committer.magic.enabled': 'true',
    'fs.s3a.committer.name': 'magicv2',
    'fs.s3a.committer.magic.track.commits.in.memory.enabled': 'true',
    'fs.s3a.committer.magic.overwrite.and.commit': 'true',
}


def hail_configurations(vep_profile: Optional[VEPProfileManifest] = None, set_hail_cloud: bool = True) -> list[dict]:
    spark_defaults = {
        'spark.jars': f'local://{HAIL_JAR_PATH}',
        'spark.driver.extraClassPath': EXTRA_CLASSPATH,
        'spark.executor.extraClassPath': EXTRA_CLASSPATH,
        'spark.serializer': 'org.apache.spark.serializer.KryoSerializer',
        'spark.kryo.registrator': 'is.hail.kryo.HailKryoRegistrator',
        'spark.task.maxFailures': '20',
        'spark.driver.extraJavaOptions': '-Xss4M',
        'spark.executor.extraJavaOptions': '-Xss4M',
        'spark.executorEnv.PYTHONHASHSEED': '0',
        'spark.yarn.appMasterEnv.PYTHONHASHSEED': '0',
        'spark.executorEnv.HAIL_WORKER_OFF_HEAP_MEMORY_PER_CORE_MB': str(OFF_HEAP_MEMORY_PER_CORE_MB),
        'spark.pyspark.python': EMR_PYTHON,
    }
    spark_env_export = {
        'PYSPARK_PYTHON': EMR_PYTHON,
        'SPARK_DIST_CLASSPATH': '$(hadoop classpath)',
    }
    if set_hail_cloud:
        # HAIL_CLOUD=aws needs a Hail build whose RouterFS accepts 'aws'. Released Hail
        # wheels without it read s3:// through Hadoop S3A when HAIL_CLOUD is unset.
        spark_defaults['spark.executorEnv.HAIL_CLOUD'] = 'aws'
        spark_defaults['spark.yarn.appMasterEnv.HAIL_CLOUD'] = 'aws'
        spark_env_export['HAIL_CLOUD'] = 'aws'
    if vep_profile is not None:
        spark_defaults['spark.executorEnv.VEP_CONFIG_URI'] = VEP_CONFIG_URI
        spark_defaults['spark.yarn.appMasterEnv.VEP_CONFIG_URI'] = VEP_CONFIG_URI
        spark_defaults['spark.executor.cores'] = str(vep_profile.executor_cores)
        spark_env_export['VEP_CONFIG_URI'] = VEP_CONFIG_URI
    return [
        {'Classification': 'core-site', 'Properties': copy.deepcopy(S3A_CORE_SITE_PROPERTIES)},
        {'Classification': 'spark-defaults', 'Properties': spark_defaults},
        {'Classification': 'spark', 'Properties': {'maximizeResourceAllocation': 'true'}},
        {
            'Classification': 'spark-env',
            'Configurations': [{'Classification': 'export', 'Properties': spark_env_export}],
            'Properties': {},
        },
    ]


def check_wheel_uri(wheel: str) -> None:
    parsed = urlparse(wheel)
    filename = os.path.basename(parsed.path)
    if parsed.scheme != 's3' or not parsed.netloc or not (filename.startswith('hail-') and filename.endswith('.whl')):
        raise typer.BadParameter(
            '--wheel must be an S3 URI of a Hail wheel, e.g. s3://my-bucket/hail-0.2.140-py3-none-any.whl'
        )


def bootstrap_script(name: str = 'install-hail-emr') -> bytes:
    return ir.files('hailtop.hailctl.emr').joinpath(f'resources/{name}.sh').read_bytes()


def bootstrap_uri(wheel: str, script: bytes, name: str = 'install-hail-emr') -> str:
    """Content-addressed location next to the wheel, so the bootstrap needs no extra bucket."""
    return f"{wheel.rsplit('/', 1)[0]}/bootstrap/{name}-{hashlib.sha256(script).hexdigest()}.sh"


def build_run_job_flow_kwargs(
    *,
    cluster_name: str,
    bootstrap_s3_uri: str,
    wheel: str,
    num_workers: int,
    master_instance_type: str,
    worker_instance_type: str,
    subnet_id: Optional[str],
    service_access_security_group: Optional[str],
    log_uri: Optional[str],
    idle_timeout: int,
    vep_profile: Optional[VEPProfileManifest] = None,
    vep_bootstrap_actions: Optional[list[dict]] = None,
    service_role: str = DEFAULT_SERVICE_ROLE,
    instance_profile: str = DEFAULT_INSTANCE_PROFILE,
    set_hail_cloud: bool = True,
) -> dict:
    instances: dict = {
        'InstanceGroups': [
            {'Name': 'Primary', 'InstanceRole': 'MASTER', 'InstanceType': master_instance_type, 'InstanceCount': 1},
            {
                'Name': 'Core',
                'InstanceRole': 'CORE',
                'InstanceType': worker_instance_type,
                'InstanceCount': num_workers,
            },
        ],
        'KeepJobFlowAliveWhenNoSteps': True,
        'TerminationProtected': False,
    }
    if subnet_id is not None:
        instances['Ec2SubnetId'] = subnet_id
    if service_access_security_group is not None:
        instances['ServiceAccessSecurityGroup'] = service_access_security_group
    kwargs: dict = {
        'Name': cluster_name,
        'ReleaseLabel': EMR_RELEASE_LABEL,
        'Applications': [{'Name': 'Spark'}],
        'Configurations': hail_configurations(vep_profile, set_hail_cloud),
        'BootstrapActions': [
            {
                'Name': 'install-hail',
                'ScriptBootstrapAction': {
                    'Path': bootstrap_s3_uri,
                    'Args': [wheel] if set_hail_cloud else [wheel, '--no-hail-cloud'],
                },
            }
        ],
        'Instances': instances,
        'AutoTerminationPolicy': {'IdleTimeout': idle_timeout},
        'ServiceRole': service_role,
        'JobFlowRole': instance_profile,
        'VisibleToAllUsers': True,
        'Tags': [
            {'Key': 'for-use-with-amazon-emr-managed-policies', 'Value': 'true'},
            {'Key': 'hailctl', 'Value': 'emr'},
        ],
    }
    if vep_profile is not None:
        kwargs['BootstrapActions'].extend(copy.deepcopy(vep_bootstrap_actions or []))
        # Cache and LoFTEE data are installed on the profile-sized volume of every node.
        ebs = {
            'EbsBlockDeviceConfigs': [
                {
                    'VolumeSpecification': {'VolumeType': 'gp3', 'SizeInGB': vep_profile.storage_size_gb},
                    'VolumesPerInstance': 1,
                }
            ],
            'EbsOptimized': True,
        }
        for group in instances['InstanceGroups']:
            group['EbsConfiguration'] = copy.deepcopy(ebs)
        kwargs['Tags'].extend([
            {'Key': 'hail-vep-reference-genome', 'Value': vep_profile.reference_genome},
            {'Key': 'hail-vep-version', 'Value': vep_profile.vep_version},
            {'Key': 'hail-loftee-version', 'Value': vep_profile.loftee_version},
        ])
    if log_uri is not None:
        kwargs['LogUri'] = log_uri
    return kwargs


def _vep_bootstraps(
    wheel: str, vep: str, vep_manifest: Optional[str], region: Optional[str]
) -> tuple[VEPProfileManifest, list[dict], list[tuple[str, bytes]]]:
    if vep != 'GRCh38':
        raise typer.BadParameter('--vep currently supports only GRCh38.')
    if vep_manifest is None:
        raise typer.BadParameter('--vep requires --vep-manifest, a JSON profile of the VEP resources to install.')
    resolved_region = emr.resolve_region(region)
    try:
        profile = load_vep_profile(vep_manifest)
        profile.validate_region(resolved_region)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    if profile.mode == 'mount':
        # One bootstrap mounts the extracted cache and LoFTEE data from S3 instead of copying them.
        mount_script = bootstrap_script('install-vep-emr-mount')
        mount_uri = bootstrap_uri(wheel, mount_script, 'install-vep-emr-mount')
        actions = [
            {
                'Name': 'install-vep-grch38-mount',
                'ScriptBootstrapAction': {'Path': mount_uri, 'Args': profile.mount_bootstrap_args(resolved_region)},
            }
        ]
        return profile, actions, [(mount_uri, mount_script)]

    vep_script = bootstrap_script('install-vep-emr')
    loftee_script = bootstrap_script('install-loftee-emr')
    vep_uri = bootstrap_uri(wheel, vep_script, 'install-vep-emr')
    loftee_uri = bootstrap_uri(wheel, loftee_script, 'install-loftee-emr')
    actions = [
        {
            'Name': 'install-vep-grch38',
            'ScriptBootstrapAction': {'Path': vep_uri, 'Args': profile.base_bootstrap_args(resolved_region)},
        },
        {
            'Name': 'install-loftee-grch38',
            'ScriptBootstrapAction': {'Path': loftee_uri, 'Args': profile.loftee_bootstrap_args()},
        },
    ]
    return profile, actions, [(vep_uri, vep_script), (loftee_uri, loftee_script)]


def start(
    cluster_name: str,
    wheel: str,
    region: Optional[str],
    subnet_id: Optional[str],
    service_access_security_group: Optional[str],
    num_workers: int,
    master_instance_type: str,
    worker_instance_type: Optional[str],
    log_uri: Optional[str],
    idle_timeout: int,
    dry_run: bool,
    vep: Optional[str] = None,
    vep_manifest: Optional[str] = None,
    *,
    service_role: str = DEFAULT_SERVICE_ROLE,
    instance_profile: str = DEFAULT_INSTANCE_PROFILE,
    set_hail_cloud: bool = True,
) -> None:
    check_wheel_uri(wheel)
    for option, value in (('--service-role', service_role), ('--instance-profile', instance_profile)):
        if not value.strip():
            raise typer.BadParameter(f'{option} must not be empty.')
    if idle_timeout < 60 or idle_timeout > 604800:
        raise typer.BadParameter('--idle-timeout must be between 60 and 604800 seconds.')
    if vep is None and vep_manifest is not None:
        raise typer.BadParameter('--vep-manifest requires --vep GRCh38.')
    script = bootstrap_script()
    bootstrap_s3_uri = bootstrap_uri(wheel, script)
    uploads = [(bootstrap_s3_uri, script)]

    vep_profile = None
    vep_bootstrap_actions = None
    if vep is not None:
        vep_profile, vep_bootstrap_actions, vep_uploads = _vep_bootstraps(wheel, vep, vep_manifest, region)
        uploads.extend(vep_uploads)
    if worker_instance_type is None:
        worker_instance_type = vep_profile.recommended_core_instance_type if vep_profile else DEFAULT_INSTANCE_TYPE

    kwargs = build_run_job_flow_kwargs(
        cluster_name=cluster_name,
        bootstrap_s3_uri=bootstrap_s3_uri,
        wheel=wheel,
        num_workers=num_workers,
        master_instance_type=master_instance_type,
        worker_instance_type=worker_instance_type,
        subnet_id=subnet_id,
        service_access_security_group=service_access_security_group,
        log_uri=log_uri,
        idle_timeout=idle_timeout,
        vep_profile=vep_profile,
        vep_bootstrap_actions=vep_bootstrap_actions,
        service_role=service_role,
        instance_profile=instance_profile,
        set_hail_cloud=set_hail_cloud,
    )
    if dry_run:
        print(json.dumps(kwargs, indent=2))
        return
    client = emr.emr_client(region)
    if vep_profile is not None:
        for warning in vep_profile.region_warnings(emr.resolve_region(region), emr.s3_bucket_region):
            print(f'Warning: {warning}.', file=sys.stderr)
    for uri, data in uploads:
        emr.upload_to_s3(uri, data)
    resp = client.run_job_flow(**kwargs)
    print(f"Started cluster {resp['JobFlowId']}.")
