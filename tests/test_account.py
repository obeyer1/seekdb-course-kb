import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import jwt
from pydantic import ValidationError

from app.auth import PasswordChange, ProfileUpdate, hash_password, jwt_secret
from tests.seekdb_case import SeekDBTestCase


class AccountValidationTest(unittest.TestCase):
    def test_display_name(self):
        self.assertEqual(ProfileUpdate(display_name="  小林  ").display_name, "小林")
        self.assertEqual(len(ProfileUpdate(display_name="林" * 80).display_name), 80)
        for invalid in ["", " \t ", "林" * 81]:
            with self.assertRaises(ValidationError):
                ProfileUpdate(display_name=invalid)

    def test_password_limits_and_whitespace(self):
        for size in [7, 129]:
            with self.assertRaises(ValidationError):
                PasswordChange(current_password="current", new_password="新" * size)
        for value in [" 新密码abc ", "新" * 128]:
            body = PasswordChange(current_password="current", new_password=value)
            self.assertEqual(body.new_password.get_secret_value(), value)
            self.assertNotIn(value, repr(body))


class AccountSeekDBTest(SeekDBTestCase):
    def account(self, role):
        name, password = role + secrets.token_hex(4), secrets.token_hex(12)
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("INSERT INTO users (username, display_name, role, password_hash) VALUES (%s,%s,%s,%s)",
                           (name, name, role, hash_password(password)))
        login = self.login(name, password)
        self.assertEqual(login.status_code, 200)
        return name, password, {"Authorization": "Bearer " + login.json()["access_token"]}

    def login(self, name, password):
        return self.client.post("/auth/login", json={"username": name, "password": password})

    def change(self, headers, current, new):
        return self.client.put("/auth/me/password", headers=headers,
                               json={"current_password": current, "new_password": new})

    def test_rename_and_course_visibility(self):
        _, _, teacher = self.account("teacher")
        _, _, student = self.account("student")
        course = self.client.post("/courses", headers=teacher, json={"title": "数据库", "capacity": 1}).json()
        for auth, name in [(teacher, "林老师"), (student, "周同学")]:
            before = self.client.get("/auth/me", headers=auth).json()
            self.assertEqual(set(before), {"id", "username", "display_name", "role"})
            for value in [" " + name + " ", name]:
                updated = self.client.patch("/auth/me", headers=auth, json={"display_name": value})
                self.assertEqual(updated.status_code, 200)
                self.assertEqual(updated.json(), {**before, "display_name": name})
            self.assertEqual(self.client.get("/auth/me", headers=auth).json(), updated.json())
        details = self.client.get(f"/courses/{course['id']}", headers=student)
        self.assertEqual(details.json()["teacher_name"], "林老师")
        found = self.client.get("/courses", headers=student, params={"q": "林老师"}).json()
        self.assertIn(course["id"], [row["id"] for row in found])

    def test_only_self_and_allowed_fields(self):
        name, password, auth = self.account("student")
        self.assertEqual(self.client.patch("/auth/me", json={"display_name": "小林"}).status_code, 401)
        self.assertEqual(self.change({}, password, "新密码012345").status_code, 401)
        for field, value in [("id", 1), ("role", "teacher"), ("username", "changed"), ("auth_version", 1)]:
            data = {"display_name": "小林", field: value}
            self.assertEqual(self.client.patch("/auth/me", headers=auth, json=data).status_code, 422)
        me = self.client.get("/auth/me", headers=auth).json()
        self.assertEqual((me["display_name"], me["role"]), (name, "student"))
        rejected = self.client.put("/auth/me/password", headers=auth,
                                   json={"id": 1, "current_password": password, "new_password": "新密码012345"})
        self.assertEqual(rejected.status_code, 422)
        self.assertNotIn(password, rejected.text)

    def test_invalid_password_does_not_expire_session_or_echo_secrets(self):
        name, password, headers = self.account("student")
        for current, new, code in [("wrong", "新密码012345", 400), (password, password, 422),
                                   (password, "short", 422), (password, "x" * 129, 422)]:
            result = self.change(headers, current, new)
            self.assertEqual(result.status_code, code)
            self.assertNotIn(current, result.text)
            self.assertNotIn(new, result.text)
        self.assertEqual(self.client.get("/auth/me", headers=headers).status_code, 200)
        self.assertEqual(self.login(name, password).status_code, 200)
        self.assertNotIn(password, self.login("invalid name", password).text)

    def test_password_invalidates_only_this_account_including_legacy_tokens(self):
        _, _, other = self.account("teacher")
        for role in ("teacher", "student"):
            name, password, auth = self.account(role)
            token = auth["Authorization"].split()[1]
            claims = jwt.decode(token, jwt_secret(), algorithms=["HS256"])
            self.assertEqual(claims.pop("ver"), 0)
            legacy = {"Authorization": "Bearer " + jwt.encode(claims, jwt_secret(), algorithm="HS256")}
            self.assertEqual(self.client.get("/auth/me", headers=legacy).status_code, 200)
            new = " 新密码" + secrets.token_hex(8) + " "
            changed = self.change(auth, password, new)
            self.assertEqual((changed.status_code, changed.content), (204, b""))
            for old in (auth, legacy):
                self.assertEqual(self.client.get("/auth/me", headers=old).status_code, 401)
                self.assertEqual(self.client.get("/courses", headers=old).status_code, 401)
            self.assertEqual(self.login(name, password).status_code, 401)
            self.assertEqual(self.login(name, new.strip()).status_code, 401)
            fresh = self.login(name, new).json()
            self.assertEqual(self.client.get("/auth/me", headers={
                "Authorization": "Bearer " + fresh["access_token"]}).status_code, 200)
            self.assertEqual(self.client.get("/auth/me", headers=other).status_code, 200)

    def test_concurrent_password_changes(self):
        name, password, auth = self.account("student")
        barrier = Barrier(2)

        def together(new):
            barrier.wait(timeout=5)
            return hash_password(new)

        choices = [secrets.token_hex(12), secrets.token_hex(12)]
        with patch("app.auth.hash_password", side_effect=together), ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda new: self.change(auth, password, new).status_code, choices))
        self.assertCountEqual(results, [204, 401])
        self.assertEqual(self.login(name, choices[results.index(204)]).status_code, 200)
        self.assertEqual(self.login(name, choices[results.index(401)]).status_code, 401)
