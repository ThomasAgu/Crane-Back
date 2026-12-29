import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.config import constants
from api.db import models, schemas
from api.db.crud import user_crud
from api.routes import auth_routes
from api.services.permissions import auth_service

SECRET = "test-secret-with-at-least-32-characters"


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        models.Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        for name in ("ADMIN", "OPERATOR", "PROFESSOR", "USER"):
            self.db.add(models.Role(name=name))
            self.db.commit()
        secret_patch = patch.object(auth_service, "JWT_SECRET", SECRET)
        secret_patch.start()
        self.addCleanup(secret_patch.stop)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)

    def register(self, email="ana@example.com", password="clave-123"):
        return auth_routes.register(
            schemas.UserCreate(email=email, password=password, full_name="Ana"), self.db
        )

    def decode(self, token):
        return auth_service.decode_token(f"Bearer {token}", SECRET, "HS256")

    def test_register_and_login_return_expiring_tokens(self):
        login_data = schemas.UserLogin(email="ana@example.com", password="clave-123")
        for response in (self.register(), auth_routes.login(login_data, self.db)):
            payload = self.decode(response["access_token"])
            self.assertEqual(payload["roles"], ["USER"])
            expires_at = datetime.fromisoformat(response["expiration_time"])
            self.assertEqual(int(expires_at.timestamp()), payload["exp"])
            self.assertGreater(expires_at, datetime.now(timezone.utc))

    def test_login_rejects_wrong_password(self):
        self.register()
        with self.assertRaises(HTTPException) as error:
            auth_routes.login(
                schemas.UserLogin(email="ana@example.com", password="otra"), self.db
            )
        self.assertEqual(error.exception.status_code, 401)

    def test_same_password_gets_different_hashes(self):
        self.register("a@example.com")
        self.register("b@example.com")
        first, second = user_crud.get_all(self.db)
        self.assertNotEqual(first.password, second.password)

    def test_rejects_invalid_tokens(self):
        expired = datetime.now(timezone.utc) - timedelta(minutes=1)
        valid_until = datetime.now(timezone.utc) + timedelta(minutes=1)
        headers = {
            "expired": "Bearer " + jwt.encode({"user_id": 1, "exp": expired}, SECRET),
            "without exp": "Bearer " + jwt.encode({"user_id": 1}, SECRET),
            "default secret": "Bearer " + jwt.encode({"user_id": 1, "exp": valid_until}, "secret"),
            "malformed header": "token",
        }
        for name, header in headers.items():
            with self.subTest(name), self.assertRaises(HTTPException) as error:
                auth_service.decode_token(header, SECRET, "HS256")
            self.assertEqual(error.exception.status_code, 401)

    def test_ensure_admin_creates_admin_once(self):
        for _ in range(2):
            user_crud.ensure_admin(self.db, "admin@example.com", "clave-123")
        users = user_crud.get_all(self.db)
        self.assertEqual(len(users), 1)
        roles = {role.name for role in auth_service.get_roles_by_user(self.db, users[0])}
        self.assertEqual(roles, {"ADMIN", "USER"})

    def test_ensure_admin_does_not_promote_existing_user(self):
        self.register()
        user_crud.ensure_admin(self.db, "ana@example.com", "clave-123")
        roles = auth_service.get_roles_by_user(self.db, user_crud.get_all(self.db)[0])
        self.assertEqual([role.name for role in roles], ["USER"])

    def test_missing_jwt_secret_generates_a_random_one(self):
        with patch.dict("os.environ", {"JWT_SECRET": ""}):
            first, second = constants.load_jwt_secret(), constants.load_jwt_secret()
        self.assertNotEqual(first, second)
        self.assertGreaterEqual(len(first), 32)


if __name__ == "__main__":
    unittest.main()
