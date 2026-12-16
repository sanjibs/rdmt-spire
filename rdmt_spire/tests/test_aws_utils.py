import os
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from astropy.table import Table
from botocore.exceptions import ConnectionClosedError

from rdmt_spire.utilities import aws_utils
from rdmt_spire.utilities.aws_utils import (
    Boto3ClientWrapper,
    SSMClient,
    csv2qtable,
    fetch_parameters_from_path,
    file_exists,
    load_file_object,
)


@pytest.fixture
def boto_client(monkeypatch):
    client = Mock()
    monkeypatch.setattr(aws_utils.boto3, "client", Mock(return_value=client))
    return client


def test_ssm_wrapper_caches_individual_parameters(boto_client):
    boto_client.get_parameters.side_effect = [
        {"Parameters": [{"Name": "/b", "Value": "2"}, {"Name": "/a", "Value": "1"}], "InvalidParameters": []},
        {"Parameters": [{"Name": "/c", "Value": "3"}], "InvalidParameters": [], "ResponseMetadata": {"RequestId": "new"}},
    ]
    wrapper = SSMClient()

    assert wrapper.get_parameters_dict(["/a", "/b"]) == {"/a": "1", "/b": "2"}
    assert wrapper.get_parameters_dict(["/c", "/b"]) == {"/b": "2", "/c": "3"}
    assert wrapper.get_parameters_dict(["/c", "/a"]) == {"/a": "1", "/c": "3"}
    assert boto_client.get_parameters.call_args_list == [
        call(Names=["/a", "/b"], WithDecryption=False),
        call(Names=["/c"], WithDecryption=False),
    ]


def test_ssm_get_parameters_returns_raw_response_without_caching(boto_client):
    response = {"Parameters": [{"Name": "/a", "Value": "original"}], "ResponseMetadata": {"RequestId": "id"}}
    boto_client.get_parameters.return_value = response
    wrapper = SSMClient()

    assert wrapper.get_parameters(Names=["/a"]) == response
    assert wrapper.get_parameters(Names=["/a"]) == response
    assert boto_client.get_parameters.call_count == 2


def test_ssm_wrapper_does_not_cache_invalid_parameters(boto_client):
    boto_client.get_parameters.side_effect = [
        {"Parameters": [{"Name": "/a", "Value": "1"}], "InvalidParameters": ["/b"]},
        {"Parameters": [{"Name": "/b", "Value": "2"}], "InvalidParameters": []},
    ]
    wrapper = SSMClient()

    assert wrapper.get_parameters_dict(["/a", "/b"]) == {"/a": "1"}
    assert wrapper.get_parameters_dict(["/a", "/b"]) == {"/a": "1", "/b": "2"}
    assert boto_client.get_parameters.call_args_list == [
        call(Names=["/a", "/b"], WithDecryption=False),
        call(Names=["/b"], WithDecryption=False),
    ]


def test_ssm_wrapper_does_not_cache_failures(boto_client):
    boto_client.get_parameters.side_effect = [RuntimeError("boom"), {"Parameters": []}]
    wrapper = SSMClient()

    with pytest.raises(RuntimeError):
        wrapper.get_parameters_dict(["/a"])
    assert wrapper.get_parameters_dict(["/a"]) == {}
    assert boto_client.get_parameters.call_count == 2


def test_ssm_wrapper_caches_after_retry(boto_client):
    boto_client.get_parameters.side_effect = [
        ConnectionClosedError(endpoint_url="https://ssm.example.com"),
        {"Parameters": [{"Name": "/a", "Value": "one"}]},
    ]
    wrapper = SSMClient()

    assert wrapper.get_parameters_dict(["/a"]) == {"/a": "one"}
    assert wrapper.get_parameters_dict(["/a"]) == {"/a": "one"}
    assert boto_client.get_parameters.call_count == 2
    boto_client.close.assert_called_once()


def test_ssm_wrapper_clear_cache_forces_new_request(boto_client):
    boto_client.get_parameters.side_effect = [
        {"Parameters": [{"Name": "/a", "Value": "old"}]},
        {"Parameters": [{"Name": "/a", "Value": "new"}]},
    ]
    wrapper = SSMClient()

    assert wrapper.get_parameters_dict(["/a"]) == {"/a": "old"}
    wrapper.clear_cache()
    assert wrapper.get_parameters_dict(["/a"]) == {"/a": "new"}
    assert boto_client.get_parameters.call_count == 2


def test_non_ssm_wrapper_never_caches(boto_client):
    boto_client.get_secret_value.return_value = {"SecretString": "s"}
    wrapper = Boto3ClientWrapper("secretsmanager")

    wrapper._call("get_secret_value", SecretId="x")
    wrapper._call("get_secret_value", SecretId="x")

    assert boto_client.get_secret_value.call_count == 2


def test_ssm_wrapper_caches_are_per_instance(boto_client):
    boto_client.get_parameters.side_effect = [
        {"Parameters": [{"Name": "/a", "Value": "first"}]},
        {"Parameters": [{"Name": "/a", "Value": "second"}]},
    ]
    first = SSMClient()
    second = SSMClient()

    assert first.get_parameters_dict(["/a"]) == {"/a": "first"}
    assert second.get_parameters_dict(["/a"]) == {"/a": "second"}
    assert first.get_parameters_dict(["/a"]) == {"/a": "first"}
    second.clear_cache()
    assert first.get_parameters_dict(["/a"]) == {"/a": "first"}
    assert boto_client.get_parameters.call_count == 2


def test_ssm_wrapper_does_not_cache_other_methods(boto_client):
    wrapper = SSMClient()

    wrapper._call("put_parameter", Name="/a", Value="1")
    wrapper._call("put_parameter", Name="/a", Value="1")

    assert boto_client.put_parameter.call_count == 2


@pytest.fixture
def ssm_client(monkeypatch):
    client = Mock()
    monkeypatch.setattr(aws_utils, "SSM_CLIENT", client)
    return client


def test_fetch_parameters_reuses_overlapping_cached_parameters(boto_client, monkeypatch):
    def get_parameters(**kwargs):
        return {
            "Parameters": [{"Name": name, "Value": name} for name in kwargs["Names"]],
            "InvalidParameters": [],
        }

    boto_client.get_parameters.side_effect = get_parameters
    monkeypatch.setattr(aws_utils, "SSM_CLIENT", aws_utils.SSMClient())

    assert fetch_parameters_from_path("/config", ["a", "b"]) == {"a": "/config/a", "b": "/config/b"}
    assert fetch_parameters_from_path("/config", ["b", "c"]) == {"b": "/config/b", "c": "/config/c"}
    assert boto_client.get_parameters.call_args_list == [
        call(Names=["/config/a", "/config/b"], WithDecryption=False),
        call(Names=["/config/c"], WithDecryption=False),
    ]


def test_fetch_parameters_retries_missing_parameters(boto_client, monkeypatch):
    boto_client.get_parameters.side_effect = [
        {"Parameters": [{"Name": "/config/a", "Value": "one"}], "InvalidParameters": ["/config/b"]},
        {"Parameters": [{"Name": "/config/b", "Value": "two"}], "InvalidParameters": []},
    ]
    monkeypatch.setattr(aws_utils, "SSM_CLIENT", SSMClient())

    with pytest.raises(KeyError, match="Missing.*b"):
        fetch_parameters_from_path("/config", ["a", "b"])
    assert fetch_parameters_from_path("/config", ["a", "b"]) == {"a": "one", "b": "two"}
    assert boto_client.get_parameters.call_args_list == [
        call(Names=["/config/a", "/config/b"], WithDecryption=False),
        call(Names=["/config/b"], WithDecryption=False),
    ]


@pytest.mark.parametrize("path", ["/app/config", "/app/config/"])
def test_fetch_parameters_requests_only_expected_names(path, ssm_client):
    client = ssm_client
    client.get_parameters_dict.return_value = {
        "/app/config/nested/second": "two",
        "/app/config/first": "one",
    }

    result = fetch_parameters_from_path(path, ["first", "nested/second"])

    assert result == {"first": "one", "nested/second": "two"}
    client.get_parameters_dict.assert_called_once_with(["/app/config/first", "/app/config/nested/second"])
    client.get_paginator.assert_not_called()


@pytest.mark.parametrize("count", [0, 1, 10, 11, 21])
def test_ssm_get_parameters_dict_batches_at_most_ten_names(count, boto_client):
    names = [f"param{i}" for i in range(count)]

    def get_parameters(**kwargs):
        return {"Parameters": [{"Name": name, "Value": name} for name in kwargs["Names"]]}

    boto_client.get_parameters.side_effect = get_parameters
    wrapper = SSMClient()

    result = wrapper.get_parameters_dict(names)

    assert result == {name: name for name in names}
    assert boto_client.get_parameters.call_args_list == [
        call(Names=names[start:start + 10], WithDecryption=False)
        for start in range(0, count, 10)
    ]


def test_ssm_get_parameters_dict_batches_only_uncached_names(boto_client):
    names = [f"param{i}" for i in range(21)]
    boto_client.get_parameters.side_effect = lambda **kwargs: {
        "Parameters": [{"Name": name, "Value": name} for name in kwargs["Names"]]
    }
    wrapper = SSMClient()
    wrapper.get_parameters_dict(names[::2])
    boto_client.get_parameters.reset_mock()

    assert wrapper.get_parameters_dict(names) == {name: name for name in names}
    boto_client.get_parameters.assert_called_once_with(Names=names[1::2], WithDecryption=False)


def test_fetch_parameters_passes_all_names_to_ssm_client(ssm_client):
    names = [f"param{i}" for i in range(21)]
    full_names = [f"/config/{name}" for name in names]
    ssm_client.get_parameters_dict.return_value = {name: name for name in full_names}

    assert fetch_parameters_from_path("/config", names) == dict(zip(names, full_names))
    ssm_client.get_parameters_dict.assert_called_once_with(full_names)


def test_fetch_parameters_raises_for_missing_names(ssm_client):
    client = ssm_client
    client.get_parameters_dict.return_value = {"/config/present": "value"}

    with pytest.raises(KeyError, match="Missing expected SSM parameters.*missing"):
        fetch_parameters_from_path("/config/", ["present", "missing"])


def test_fetch_parameters_empty_list_does_not_request_parameters(ssm_client):
    assert fetch_parameters_from_path("/config/", []) == {}
    ssm_client.get_parameters_dict.assert_not_called()


def test_fetch_parameters_deduplicates_names_without_caching(ssm_client):
    client = ssm_client
    client.get_parameters_dict.side_effect = [
        {"/config/name": "first"},
        {"/config/name": "updated"},
    ]

    assert fetch_parameters_from_path("/config/", ["name", "name"]) == {"name": "first"}
    assert fetch_parameters_from_path("/config/", ["name"]) == {"name": "updated"}
    assert client.get_parameters_dict.call_args_list == [
        call(["/config/name"]),
        call(["/config/name"]),
    ]


def test_load_file_object_local_file1(tmp_path):
    # Check a local file with path beginning with slash
    local_file = tmp_path / "mykey"
    local_file.write_text("content")

    result = load_file_object(str(local_file.parent), local_file.name)
    assert result.read() == b"content"

def test_load_file_object_local_file2(tmp_path, monkeypatch):
    # Check a local file whose path does not being with a slash (i.e., relative path)
    data_dir = tmp_path / "test_data"
    data_dir.mkdir()
    target = data_dir / "check.txt"
    target.write_text("abc")    
    monkeypatch.chdir(tmp_path)  # Change the current working directory to the temp path
    local_file = Path(os.path.join('test_data', 'check.txt'))

    result = load_file_object(str(local_file.parent), local_file.name)
    assert result.read() == b"abc"


def test_file_exists_local_file1(tmp_path, monkeypatch):
    # Check a local file whose path does not being with a slash (i.e., relative path)
    data_dir = tmp_path / "test_data"
    data_dir.mkdir()
    target = data_dir / "check.txt"
    target.write_text("abc")    
    monkeypatch.chdir(tmp_path)  # Change the current working directory to the temp path
    local_file = Path(os.path.join('test_data', 'check.txt'))
    assert file_exists(str(local_file.parent), local_file.name) is True

def test_file_exists_local_file2(tmp_path, monkeypatch):
    # Check a local file whose path does not being with a slash (i.e., relative path)
    data_dir = tmp_path / "test_data"
    data_dir.mkdir()
    monkeypatch.chdir(tmp_path)  # Change the current working directory to the temp path

    df=Table({"a": [1, 3], "b": [2, 4]})
    local_file = Path(os.path.join('test_data', 'check.ecsv'))
    df.write(str(local_file), format="ascii.ecsv")
    table = csv2qtable(str(local_file.parent), local_file.name)
    print(table)
    assert len(table) == 2
    assert 'a' in table.colnames
    assert 'b' in table.colnames

    local_file = Path(os.path.join('test_data', 'check.csv'))
    df.write(str(local_file), format="ascii.csv")
    table = csv2qtable(str(local_file.parent), local_file.name)
    print(table)
    assert len(table) == 2
    assert 'a' in table.colnames
    assert 'b' in table.colnames



@pytest.mark.skip(reason="S3 access required for this test")
def test_s3_access():
    bucket = "s3://stpubdata"
    key="gaia/gaia_dr3/public/hats/gaia/partition_info.csv"
    from botocore import UNSIGNED
    from botocore.config import Config

    assert file_exists(bucket, key,config=Config(signature_version=UNSIGNED)) is True

    content = load_file_object(bucket, key,config=Config(signature_version=UNSIGNED)).read()
    assert len(content) > 0

    table = csv2qtable(bucket, key,config=Config(signature_version=UNSIGNED))
    assert 'norder' in table.colnames
    assert 'npix' in table.colnames
    assert len(table) > 0


