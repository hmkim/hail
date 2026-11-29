from typing import Optional

import typer

from hailtop.aiotools.router_fs import RouterAsyncFS
from hailtop.utils import async_to_blocking


def resolve_region(region: Optional[str]) -> str:
    """Return `region`, or the region boto3 resolves the way the AWS CLI does.

    That is the AWS_REGION / AWS_DEFAULT_REGION environment variables or the
    profile set by `aws configure`.
    """
    import boto3  # pylint: disable=import-outside-toplevel

    resolved = region or boto3.session.Session().region_name
    if resolved is None:
        raise typer.BadParameter(
            'Could not determine the AWS region. Use --region, or run `aws configure set region <region>`.'
        )
    return resolved


def emr_client(region: Optional[str]):
    import boto3  # pylint: disable=import-outside-toplevel

    return boto3.session.Session(region_name=resolve_region(region)).client('emr')


def s3_bucket_region(bucket: str, client=None) -> str:
    if client is None:
        import boto3  # pylint: disable=import-outside-toplevel

        client = boto3.client('s3')
    location = client.get_bucket_location(Bucket=bucket).get('LocationConstraint')
    if location in (None, ''):
        return 'us-east-1'
    if location == 'EU':
        return 'eu-west-1'
    return location


def upload_to_s3(dest_uri: str, data: bytes) -> None:
    """Write bytes to an s3:// URI through Hail's RouterAsyncFS."""

    async def _upload() -> None:
        async with RouterAsyncFS() as fs:
            await fs.write(dest_uri, data)

    async_to_blocking(_upload())
