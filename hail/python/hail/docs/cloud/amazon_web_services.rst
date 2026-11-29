===================
Amazon Web Services
===================

``hailctl emr`` (experimental)
------------------------------

``hailctl emr`` starts Amazon EMR on EC2 clusters for Hail, much like ``hailctl dataproc`` does on
Google Cloud. It supports one EMR release, ``emr-spark-8.1.0`` (Spark 4.1 and Scala 2.13), and
Python 3.12.

Prerequisites
~~~~~~~~~~~~~

* The AWS CLI configured with a default region (``aws configure``).
* The EMR default roles (``aws emr create-default-roles``).
* A Hail wheel built for Spark 4.1, uploaded to S3. The cluster downloads it with its instance
  profile, so that profile must be able to read it, and your credentials must be able to write
  next to it (``hailctl`` stores its bootstrap script in a ``bootstrap/`` folder there).
* If the wheel's bucket (or any bucket your jobs use) is encrypted with a customer-managed KMS key
  (SSE-KMS), the cluster's instance profile (``EMR_EC2_DefaultRole`` by default) needs
  ``kms:Decrypt`` and ``kms:GenerateDataKey`` on that key. Buckets that use the default S3
  encryption (SSE-S3) need nothing extra.
* The cluster needs internet access (for example through a NAT gateway) to install Python
  packages.

Starting and using a cluster
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    hailctl emr start my-cluster --wheel s3://my-bucket/hail-0.2.140-py3-none-any.whl

Clusters shut down after one idle hour; change this with ``--idle-timeout`` (seconds).
Use ``--subnet-id`` and ``--service-access-security-group`` to start a cluster in a private subnet.

Submit a Python script (an ``s3://`` URI, or a local file with ``--upload-to``) and wait for it:

.. code-block:: text

    hailctl emr submit CLUSTER_ID my_script.py --upload-to s3://my-bucket/scripts/

List or terminate clusters:

.. code-block:: text

    hailctl emr list
    hailctl emr stop CLUSTER_ID

Notes
~~~~~

Amazon EMR 8.1 reads and writes ``s3://`` paths with S3A, and ``hailctl emr`` enables the MagicV2
committer. After a failed job, remove the output path before retrying. Add an S3 lifecycle rule to
abort incomplete multipart uploads.

Variant Effect Predictor (VEP)
------------------------------

VEP and LoFTEE can be installed when you start a GRCh38 cluster:

.. code-block:: text

    hailctl emr start my-cluster --wheel s3://my-bucket/hail-0.2.140-py3-none-any.whl \
        --vep GRCh38 --vep-manifest ./vep-grch38-profile.json

Then, as on Dataproc, Hail finds the configuration on its own:

.. code-block:: python

    annotated = hl.vep(dataset)

Hail does not publish AWS VEP resources, so you supply a JSON profile that describes yours: the
container image (pinned by digest), the S3 locations and SHA256 checksums of the VEP cache,
configuration and LoFTEE data, the AWS regions it supports, the disk size, the recommended worker
instance type, and process limits. The profile's regions, image registry and buckets should match
the cluster's region; ``hailctl`` warns when they differ. Resources are installed on every node when
the cluster starts, so an existing cluster cannot be given VEP and must be recreated with ``--vep``.

Only the commands in the profile can run VEP: the container runs behind a root-owned wrapper that
checks every argument, and the ``hadoop`` and ``yarn`` users may call only that wrapper.
