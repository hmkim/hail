#!/bin/bash
# Install a Hail wheel on every EMR node.
# Arguments:
#   1 wheel S3 URI
#   2 optional --no-hail-cloud: do not write HAIL_CLOUD=aws to /etc/environment

set -euxo pipefail

wheel_uri=$1
wheel_filename=${wheel_uri##*/}
if [[ ! "${wheel_filename}" =~ ^hail-.+\.whl$ ]]; then
    echo "wheel URI does not end in a valid Hail wheel filename: ${wheel_uri}" >&2
    exit 1
fi
wheel_path=/tmp/${wheel_filename}

# Bootstrap actions run while EMR is still installing its own packages on the node
# (for example the SSM agent), so the RPM lock can be busy. dnf does not wait for
# the lock; retry until it is free.
dnf_install() {
    local attempt
    for attempt in $(seq 1 30); do
        if sudo dnf install -y "$@"; then
            return 0
        fi
        echo "dnf install failed (attempt ${attempt}/30); retrying in 10 s" >&2
        sleep 10
    done
    return 1
}

dnf_install gcc-c++ openblas-devel lapack-devel python3.12 python3.12-pip

aws s3 cp "${wheel_uri}" "${wheel_path}"
# EMR provides Spark. Installing the wheel with its dependencies would make pip
# download and build the PyPI pyspark sdist (hundreds of MB) only to remove it.
# Install the wheel alone, then every dependency except pyspark.
sudo python3.12 -m pip install --no-deps "${wheel_path}"
requirements_path=/tmp/hail-requirements-without-pyspark.txt
python3.12 - "${wheel_path}" > "${requirements_path}" <<'EOF'
import re
import sys
import zipfile
from email.parser import Parser

with zipfile.ZipFile(sys.argv[1]) as wheel:
    metadata_name = next(n for n in wheel.namelist() if n.endswith('.dist-info/METADATA'))
    metadata = Parser().parsestr(wheel.read(metadata_name).decode())
for requirement in metadata.get_all('Requires-Dist') or []:
    name = re.split(r'[\s<>=!~;\[(]', requirement, maxsplit=1)[0]
    if name.lower().replace('_', '-') == 'pyspark' or 'extra ==' in requirement:
        continue
    print(requirement)
EOF
sudo python3.12 -m pip install -r "${requirements_path}"
# A pyspark from PyPI would shadow EMR's Spark; make sure none is present.
if sudo python3.12 -m pip show pyspark > /dev/null 2>&1; then
    sudo python3.12 -m pip uninstall -y pyspark
fi

site_packages=$(sudo python3.12 -m pip show hail | grep -E '^Location:' | sed -E 's/^Location: //')
if [[ -z "${site_packages}" ]]; then
    echo "could not determine where pip installed hail" >&2
    exit 1
fi

sudo mkdir -p /usr/lib/hail
sudo cp "${site_packages}/hail/backend/hail-all-spark.jar" /usr/lib/hail/hail-all-spark.jar

if [[ "${2:-}" != "--no-hail-cloud" ]]; then
    echo 'HAIL_CLOUD=aws' | sudo tee -a /etc/environment
fi
