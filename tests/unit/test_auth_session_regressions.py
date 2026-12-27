from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine
from starlette.requests import Request

from app.api import users as users_api
from app.core import auth
from app.core.time_utils import get_utc_now
from app.models.user import User, UserRole, UserUpdate
from app.models.user_session import UserSession


class _FakeExecResult:
    def __init__(self, value) -> None:
        self._value = value

    def first(self):
        return self._value


def _build_request(*, token: str = "token-value", client_ip: str = "127.0.0.1") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/users/me",
            "headers": [(b"cookie", f"access_token={token}".encode())],
            "client": (client_ip, 12345),
        }
    )


class AuthSessionRegressionTests(unittest.TestCase):
    def test_resolve_current_session_does_not_dirty_request_session_when_scheduling_activity_refresh(self) -> None:
        token = "token-value"
        token_hash = auth._compute_token_hash(token)
        now_utc = get_utc_now()
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine, tables=[User.__table__, UserSession.__table__])

        with Session(engine) as db:
            user = User(
                username="admin",
                full_name="管理员",
                role=UserRole.ADMIN,
                is_active=True,
                password_hash="hashed",
                username_version=1,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            user_session = UserSession(
                user_id=user.id,
                device_id="device-1",
                device_name="Chrome",
                ip_address="127.0.0.1",
                last_ip_address="127.0.0.1",
                user_agent="ua",
                token_hash=token_hash,
                last_active_at=now_utc - timedelta(seconds=auth.ACTIVITY_DEBOUNCE_SECONDS + 5),
                expires_at=now_utc + timedelta(hours=1),
            )
            db.add(user_session)
            db.commit()

            background_tasks = BackgroundTasks()
            with patch(
                "app.core.auth.decode_token",
                return_value={"type": "access", "sub": str(user.id), "username_version": 1},
            ):
                resolved_user, resolved_session = auth.resolve_current_session(
                    request=_build_request(token=token),
                    background_tasks=background_tasks,
                    db=db,
                )

            self.assertEqual(resolved_user.id, user.id)
            self.assertEqual(resolved_session.id, user_session.id)
            self.assertEqual(len(background_tasks.tasks), 1)
            self.assertFalse(
                db.dirty,
                "调度后台活跃度刷新后，不应让当前请求的 ORM Session 残留待 flush 的 user_sessions 更新",
            )


class UpdateUserRegressionTests(unittest.TestCase):
    def test_update_user_rejects_self_deactivation(self) -> None:
        current_user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )

        with (
            patch("app.api.users.get_user_by_id", return_value=current_user),
            patch("app.api.users.get_user_by_username"),self.assertRaises(HTTPException) as exc_info
        ):
            users_api.update_user(
                user_id=1,
                user_update=UserUpdate(is_active=False),
                request=_build_request(),
                db=MagicMock(),
                current_user=current_user,
            )

        self.assertEqual(exc_info.exception.status_code, 400)
        self.assertEqual(exc_info.exception.detail, "Cannot deactivate yourself")


class PasswordSecurityRegressionTests(unittest.TestCase):
    def test_change_password_enforces_rate_limit_before_password_check(self) -> None:
        current_user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )

        with (
            patch("app.api.users.enforce_rate_limit") as enforce_rate_limit,
            patch(
                "app.api.users.verify_password",
                side_effect=lambda plain, hashed: plain == "old-pass" and hashed == "hashed",
            ),
            patch("app.api.users.get_password_hash", return_value="new-hash"),
            patch("app.api.users.stage_revoke_user_sessions", return_value=[]),
            patch("app.api.users.finalize_revoked_sessions"),
            patch("app.api.users.log_user_operation"),
        ):
            users_api.change_password(
                password_request=users_api.ChangePasswordRequest(
                    old_password="old-pass",
                    new_password="new-pass",
                ),
                http_request=_build_request(),
                current_user=current_user,
                db=MagicMock(),
            )

        enforce_rate_limit.assert_called_once()

    def test_reset_admin_password_validates_actor_password_not_target_password(self) -> None:
        current_user = User(
            id=1,
            username="actor-admin",
            full_name="管理员A",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="actor-hash",
            username_version=1,
        )
        target_user = User(
            id=2,
            username="target-admin",
            full_name="管理员B",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="target-hash",
            username_version=1,
        )
        fake_db = MagicMock()

        with (
            patch("app.api.users.get_user_by_id", return_value=target_user),
            patch("app.api.users.enforce_rate_limit"),
            patch(
                "app.api.users.verify_password",
                side_effect=lambda plain, hashed: plain == "actor-pass" and hashed == "actor-hash",
            ) as verify_password,
            patch("app.api.users.get_password_hash", return_value="new-hash"),
            patch("app.api.users.stage_revoke_user_sessions", return_value=[]),
            patch("app.api.users.finalize_revoked_sessions"),
            patch("app.api.users.log_user_operation"),
        ):
            result = users_api.reset_user_password(
                user_id=2,
                password_request=users_api.ResetPasswordRequest(
                    old_password="actor-pass",
                    new_password="brand-new-pass",
                ),
                request=_build_request(),
                db=fake_db,
                current_user=current_user,
            )

        self.assertEqual(result, {"message": "密码重置成功"})
        verify_password.assert_any_call("actor-pass", "actor-hash")
        self.assertEqual(target_user.password_hash, "new-hash")

    def test_reset_password_enforces_rate_limit_before_password_check(self) -> None:
        current_user = User(
            id=1,
            username="actor-admin",
            full_name="管理员A",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="actor-hash",
            username_version=1,
        )
        target_user = User(
            id=2,
            username="target-admin",
            full_name="管理员B",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="target-hash",
            username_version=1,
        )

        with (
            patch("app.api.users.get_user_by_id", return_value=target_user),
            patch("app.api.users.enforce_rate_limit") as enforce_rate_limit,
            patch(
                "app.api.users.verify_password",
                side_effect=lambda plain, hashed: plain == "actor-pass" and hashed == "actor-hash",
            ),
            patch("app.api.users.get_password_hash", return_value="new-hash"),
            patch("app.api.users.stage_revoke_user_sessions", return_value=[]),
            patch("app.api.users.finalize_revoked_sessions"),
            patch("app.api.users.log_user_operation"),
        ):
            users_api.reset_user_password(
                user_id=2,
                password_request=users_api.ResetPasswordRequest(
                    old_password="actor-pass",
                    new_password="brand-new-pass",
                ),
                request=_build_request(),
                db=MagicMock(),
                current_user=current_user,
            )

        enforce_rate_limit.assert_called_once()


class AuthHardeningRegressionTests(unittest.TestCase):
    def test_delete_all_sessions_route_blocks_public_user(self) -> None:
        from app.api import user_sessions as sessions_api

        delete_all_route = next(
            route
            for route in sessions_api.router.routes
            if getattr(route, "path", None) == "/users/me/sessions/"
            and "DELETE" in getattr(route, "methods", set())
        )
        dependency_calls = [dep.call for dep in delete_all_route.dependant.dependencies]
        self.assertIn(sessions_api.get_non_public_current_session, dependency_calls)

        public_user = User(
            id=9,
            username="public",
            full_name="公用账户",
            role=UserRole.PUBLIC,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )
        public_session = UserSession(
            id=99,
            user_id=public_user.id,
            device_id="device-p",
            device_name="Browser",
            ip_address="127.0.0.1",
            last_ip_address="127.0.0.1",
            user_agent="ua",
            token_hash="public-hash",
            expires_at=get_utc_now() + timedelta(hours=1),
        )
        with self.assertRaises(HTTPException) as exc_info:
            sessions_api.get_non_public_current_session((public_user, public_session))
        self.assertEqual(exc_info.exception.status_code, 403)
        self.assertEqual(exc_info.exception.detail, "Public account is read-only")

    def test_http_and_sse_auth_skip_redis_completely(self) -> None:
        now_utc = get_utc_now()
        user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )
        user_session = UserSession(
            id=10,
            user_id=1,
            device_id="device-1",
            device_name="Chrome",
            ip_address="127.0.0.1",
            last_ip_address="127.0.0.1",
            user_agent="ua",
            token_hash="token-hash",
            last_active_at=now_utc,
            expires_at=now_utc + timedelta(hours=1),
        )
        db = MagicMock()
        db.exec.return_value.first.return_value = (user, user_session)
        with (
            patch("app.core.redis.get_redis") as get_redis,
            patch(
                "app.core.auth.decode_token",
                return_value={"type": "access", "sub": "1", "username_version": 1},
            ),
            patch("app.core.auth.Session") as session_factory,
        ):
            resolved = auth.resolve_current_session(_build_request(), None, db)
            session_factory.return_value.__enter__.return_value = db
            active = auth.is_token_session_active("token-hash", client_ip="127.0.0.1")

        self.assertEqual(resolved, (user, user_session))
        self.assertTrue(active)
        get_redis.assert_not_called()

    def test_update_activity_false_skips_sync_refresh_and_middleware_passes_it(self) -> None:
        from app import main as app_main

        now_utc = get_utc_now()
        user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )
        stale_session = UserSession(
            id=10,
            user_id=1,
            device_id="device-1",
            device_name="Chrome",
            ip_address="127.0.0.1",
            last_ip_address="10.0.0.2",
            user_agent="ua",
            token_hash="token-hash",
            last_active_at=now_utc - timedelta(seconds=auth.ACTIVITY_DEBOUNCE_SECONDS + 10),
            expires_at=now_utc + timedelta(hours=1),
        )
        db = MagicMock()
        db.exec.return_value.first.return_value = (user, stale_session)
        with (
            patch(
                "app.core.auth.decode_token",
                return_value={"type": "access", "sub": "1", "username_version": 1},
            ),
            patch("app.core.auth._update_user_activity_task") as refresh_task,
        ):
            auth.resolve_current_session(
                _build_request(),
                None,
                db,
                update_activity=False,
            )
        refresh_task.assert_not_called()

        fake_session_ctx = MagicMock()
        fake_session_ctx.__enter__.return_value = db
        req = _build_request()
        with (
            patch.object(app_main, "Session", return_value=fake_session_ctx),
            patch.object(app_main, "resolve_current_session") as resolve_mock,
        ):
            self.assertTrue(app_main._is_authenticated_request(req))
        self.assertIs(resolve_mock.call_args.kwargs.get("update_activity"), False)

    def test_is_token_session_active_preserves_disabled_user_session_row(self) -> None:
        now_utc = get_utc_now()
        user = User(
            id=1,
            username="disabled",
            full_name="禁用用户",
            role=UserRole.USER,
            is_active=False,
            password_hash="hashed",
            username_version=1,
        )
        user_session = UserSession(
            id=10,
            user_id=1,
            device_id="device-1",
            device_name="Chrome",
            ip_address="127.0.0.1",
            last_ip_address="127.0.0.1",
            user_agent="ua",
            token_hash="disabled-hash",
            last_active_at=now_utc,
            expires_at=now_utc + timedelta(hours=1),
        )
        db = MagicMock()
        db.exec.return_value.first.return_value = (user, user_session)
        with patch("app.core.auth.Session") as session_factory:
            session_factory.return_value.__enter__.return_value = db
            active = auth.is_token_session_active("disabled-hash", client_ip="127.0.0.1")

        self.assertFalse(active)
        db.delete.assert_not_called()
        db.commit.assert_not_called()

    def test_delete_session_and_raise_captures_token_hash_and_notifies_sse(self) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine, tables=[User.__table__, UserSession.__table__])
        with Session(engine) as db:
            user = User(
                username="admin",
                full_name="管理员",
                role=UserRole.ADMIN,
                is_active=True,
                password_hash="hashed",
                username_version=1,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            user_session = UserSession(
                user_id=user.id,
                device_id="device-1",
                device_name="Chrome",
                ip_address="127.0.0.1",
                last_ip_address="127.0.0.1",
                user_agent="ua",
                token_hash="expired-hash-123",
                expires_at=get_utc_now() - timedelta(minutes=1),
            )
            db.add(user_session)
            db.commit()
            session_id = user_session.id

            with (
                patch.object(auth.sse_manager, "notify_session_revoked") as notify_mock,
                self.assertRaises(HTTPException) as exc_info,
            ):
                auth._delete_session_and_raise(
                    db,
                    user_session,
                    detail="Session expired",
                    code=auth.AuthErrorCode.SESSION_EXPIRED,
                )

            self.assertEqual(exc_info.exception.status_code, 401)
            self.assertIsNone(db.get(UserSession, session_id))
            notify_mock.assert_called_once_with(
                token_hash="expired-hash-123",
                reason="session_revalidation_failed",
            )

    def test_finalize_revoked_sessions_notifies_sse_without_touching_redis(self) -> None:
        from app.services import session_service

        with (
            patch("app.core.redis.get_redis") as get_redis,
            patch.object(session_service.sse_manager, "notify_session_revoked") as notify_mock,
        ):
            session_service.finalize_revoked_sessions(["h1", "h2"], reason="logout")

        get_redis.assert_not_called()
        self.assertEqual(
            notify_mock.call_args_list,
            [
                unittest.mock.call(token_hash="h1", reason="logout"),
                unittest.mock.call(token_hash="h2", reason="logout"),
            ],
        )

    def test_login_user_cleans_expired_sessions_only_after_auth_succeeds(self) -> None:
        user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )
        new_session = UserSession(
            id=10,
            user_id=1,
            device_id="device-1",
            device_name="Chrome",
            ip_address="127.0.0.1",
            last_ip_address="127.0.0.1",
            user_agent="ua",
            token_hash="new-hash",
            expires_at=get_utc_now() + timedelta(hours=1),
        )
        req_payload = users_api.LoginRequest(
            username="admin",
            password="password123",
            device_id="device-1",
            device_name="Chrome",
        )

        # 1. Rate-limit 429 must not trigger cleanup.
        with (
            patch("app.api.users._check_rate_limit", side_effect=HTTPException(429, "limit")),
            patch("app.api.users.cleanup_expired_sessions") as cleanup_mock,
        ):
            with self.assertRaises(HTTPException) as exc_info:
                users_api._login_user(login_request=req_payload, http_request=_build_request(), db=MagicMock())
            self.assertEqual(exc_info.exception.status_code, 429)
            cleanup_mock.assert_not_called()

        # 2. Wrong password 401 must not trigger cleanup.
        with (
            patch("app.api.users._check_rate_limit"),
            patch("app.api.users.get_user_by_username", return_value=user),
            patch("app.api.users.verify_password", return_value=False),
            patch("app.api.users._record_failed_login"),
            patch("app.api.users.log_user_operation"),
            patch("app.api.users.log_audit_event"),
            patch("app.api.users.cleanup_expired_sessions") as cleanup_mock,
        ):
            with self.assertRaises(HTTPException) as exc_info:
                users_api._login_user(login_request=req_payload, http_request=_build_request(), db=MagicMock())
            self.assertEqual(exc_info.exception.status_code, 401)
            cleanup_mock.assert_not_called()

        # 3. Disabled user 403 must not trigger cleanup.
        disabled_user = User.model_validate({**user.model_dump(), "is_active": False})
        with (
            patch("app.api.users._check_rate_limit"),
            patch("app.api.users.get_user_by_username", return_value=disabled_user),
            patch("app.api.users.verify_password", return_value=True),
            patch("app.api.users.log_user_operation"),
            patch("app.api.users.log_audit_event"),
            patch("app.api.users.cleanup_expired_sessions") as cleanup_mock,
        ):
            with self.assertRaises(HTTPException) as exc_info:
                users_api._login_user(login_request=req_payload, http_request=_build_request(), db=MagicMock())
            self.assertEqual(exc_info.exception.status_code, 403)
            cleanup_mock.assert_not_called()

        # 4. Successful auth triggers cleanup before session creation.
        with (
            patch("app.api.users._check_rate_limit"),
            patch("app.api.users.get_user_by_username", return_value=user),
            patch("app.api.users.verify_password", return_value=True),
            patch("app.api.users.cleanup_expired_sessions", return_value=[]) as cleanup_mock,
            patch("app.api.users._check_device_limit", return_value=True),
            patch("app.api.users.create_access_token", return_value="tok"),
            patch("app.api.users.stage_create_or_refresh_user_session", return_value=(new_session, [])),
            patch("app.api.users.log_user_operation"),
            patch("app.api.users.log_audit_event"),
            patch("app.api.users._apply_login_post_commit_side_effects"),
            patch("app.api.users._clear_failed_login"),
            patch("app.api.users.get_redis", return_value=MagicMock()),
        ):
            result = users_api._login_user(login_request=req_payload, http_request=_build_request(), db=MagicMock())
            self.assertEqual(result.user.id, user.id)
            cleanup_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
