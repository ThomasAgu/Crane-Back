from urllib.parse import urlparse

from opa_client.opa import OpaClient
from fastapi import HTTPException
from api.config.constants import OPA_SERVER_URL


def get_opa_client():
    """
    Establish a connection with the OPA server.
    """
    server = urlparse(OPA_SERVER_URL)
    if not server.hostname:
        raise ValueError(f"Invalid OPA_SERVER_URL: {OPA_SERVER_URL!r}")
    opa_client = OpaClient(
        host=server.scheme + "://" + server.hostname,
        port=server.port or (443 if server.scheme == "https" else 8181),
        ssl=server.scheme == "https",
    )
    if opa_client.check_connection() != "Yes I'm here :)":
        raise HTTPException(
            status_code=404, detail="OPA server is not running"
        )
    return opa_client


def get_opa_raw_data(name):
    """
    Fetch raw data from OPA server.
    """
    opa_client = get_opa_client()
    return opa_client.get_opa_raw_data(name)


def update_or_create_opa_data(data, name):
    """
    Update or create data in OPA server.    
    """
    opa_client = get_opa_client()
    opa_client.update_or_create_opa_data(data, name)
    return True


def check_policy(package, rule_name, input_data):
    """
    Check a rule of a package with provided input data. The policy is not searched by its name because
    OPA names it after its file when it restarts.
    """
    opa_client = get_opa_client()

    response = opa_client.check_policy_rule(
        input_data=input_data, package_path=package, rule_name=rule_name
    )
    if 'result' in response:
        return response
    raise HTTPException(status_code=404, detail="Policy decision not found")


def update_policies_file(name, path, force=False):
    """
    Update the policies file.
    """
    if force:
        delete_all_policies()
    client = get_opa_client()
    client.update_opa_policy_fromfile(path, endpoint=name)  # response is True
    policies = client.get_policies_list()
    if name in policies:
        return True
    raise HTTPException(
        status_code=404, detail="The policy was not saved in the OPA server. Please check the file and try again. Also, make sure the OPA server is running."
    )


def delete_all_policies():
    """
    Delete all policies from OPA.
    """
    opa_client = get_opa_client()
    policies_list = opa_client.get_policies_list()
    for policy in policies_list:
        opa_client.delete_opa_policy(policy)
    return "All policies deleted successfully!"
