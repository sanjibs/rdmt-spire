"""Opt-in integration tests against the configured RDMT AWS environment.

Set RDMT_SPIRE_LIVE_AWS_TESTS=1 and select the AWS_PROFILE and
PROFILE_NAME_PREFIX corresponding to the target environment.
"""

import os
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("RDMT_SPIRE_LIVE_AWS_TESTS") != "1",
    reason="Set RDMT_SPIRE_LIVE_AWS_TESTS=1 to run live AWS client tests",
)


def test_ssm_client_fetches_and_caches_parameters():
    from rdmt_spire.constants.lambdas import (
        AWS_DBS,
        AWS_MONITOR_QUEUES,
        AWS_PARAMETER_PATH,
    )
    from rdmt_spire.utilities.aws_utils import SSMClient

    names = [f"{AWS_PARAMETER_PATH}{name}" for name in AWS_MONITOR_QUEUES + AWS_DBS]
    client = SSMClient()
    try:
        with patch.object(client, "_call", wraps=client._call) as call:
            first = client.get_parameters_dict(names)
            second = client.get_parameters_dict(list(reversed(names)))

        all_found = set(first) == set(names)
        assert all_found, "Expected SSM parameters were not found; check PROFILE_NAME_PREFIX"
        nonblank = all(isinstance(value, str) and value.strip() for value in first.values())
        assert nonblank, "SSM parameters must have nonblank string values"
        matches = first == second
        assert matches, "Cached parameters did not match the initial response"
        assert call.call_count == 1
    finally:
        client.client.close()

@pytest.mark.skip(reason="requires access to AWS")
def test_secrets_manager_client_fetches_secret_on_each_call():
    from rdmt_spire.constants.lambdas import AWS_PARAMETER_PATH, DB_SECRET_NAME
    from rdmt_spire.utilities.aws_utils import SSMClient
    from rdmt_spire.utilities.db_utils import SecretsManagerClient

    parameter_name = f"{AWS_PARAMETER_PATH}{DB_SECRET_NAME}"
    ssm = SSMClient()
    try:
        parameters = ssm.get_parameters_dict([parameter_name])
        found = parameter_name in parameters
        assert found, "Database secret name parameter is missing; check PROFILE_NAME_PREFIX"
        secret_name = parameters[parameter_name]
    finally:
        ssm.client.close()

    client = SecretsManagerClient()
    try:
        with patch.object(client, "_call", wraps=client._call) as call:
            first = client.get_secrets(secret_name)
            second = client.get_secrets(secret_name)

        valid = isinstance(first, dict) and bool(first) and isinstance(second, dict) and bool(second)
        assert valid, "Secrets Manager did not return nonempty JSON objects"
        assert call.call_count == 2
    finally:
        client.client.close()
