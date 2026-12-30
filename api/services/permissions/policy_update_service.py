# policy_update_service.py

from pathlib import Path
from api.clients.opa_client import update_policies_file
from api.config.constants import OPA_APPLIED_RBAC_FILE, OPA_RBAC_CONFIG_FILE, OPA_RBAC_CONFIG_NAME
from api.services.permissions.rbac_policy_service import (
    build_dynamic_rego,
    parse_role_permissions_from_rego,
    write_rego_file,
)
from api.db.database import get_db
from api.db.crud.permission_crud import populate_roles_and_permissions


def update_opa_policies_from_db(db):
    """
    1. Build dynamic Rego from DB
    2. Generate temp file
    3. Update OPA policies
    4. Save them for the next time OPA starts
    """
    rego = build_dynamic_rego(db)
    path = write_rego_file(rego)
    print("Archivo generado:", path)

    try:
        updated = update_policies_file(OPA_RBAC_CONFIG_NAME, path, force=True)
        applied = Path(OPA_APPLIED_RBAC_FILE)
        applied.parent.mkdir(parents=True, exist_ok=True)
        applied.write_text(rego, encoding="utf-8")
        return updated
    finally:
        Path(path).unlink(missing_ok=True)

def update_or_create_roles_and_permissions_in_db():
    """
    Add roles and permissions declared in the RBAC Rego file to the database.
    """
    with next(get_db()) as db:
        rego_path = OPA_RBAC_CONFIG_FILE
        role_permissions = parse_role_permissions_from_rego(rego_path)
        populate_roles_and_permissions(db, role_permissions)
