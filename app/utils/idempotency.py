# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

import secrets
from typing import Optional, Tuple

from redis.exceptions import RedisError

from app import app, redis_client

_PENDING = "pending"
_MAX_TOKEN_LEN = 64
_DEFAULT_TTL_S = 3600
# Short so a killed worker doesn't block resubmits for long
_PENDING_TTL_S = 60


def make_submission_token() -> str:
	return secrets.token_urlsafe(16)


def _make_key(scope: str, user_id: int, token: Optional[str]) -> Optional[str]:
	if not token:
		return None
	cleaned = token.strip()
	if not cleaned or len(cleaned) > _MAX_TOKEN_LEN:
		return None
	return f"idempotency:{scope}:{user_id}:{cleaned}"


def _decode(raw) -> Optional[str]:
	if isinstance(raw, bytes):
		return raw.decode("utf-8", errors="replace")
	elif isinstance(raw, str):
		return raw
	return None


def _result_of(value: Optional[str]) -> Optional[str]:
	if value and value != _PENDING:
		return value
	return None


def peek_submission_token(scope: str, user_id: int, token: Optional[str]) -> Tuple[bool, Optional[str]]:
	# (claimed already, redirect URL once that submission completed)
	key = _make_key(scope, user_id, token)
	if key is None:
		return False, None

	try:
		value = _decode(redis_client.get(key))
	except RedisError:
		app.logger.warning("Unable to read submission token %s", key, exc_info=True)
		return False, None

	if value is None:
		return False, None
	return True, _result_of(value)


def claim_submission_token(scope: str, user_id: int, token: Optional[str],
		ttl: int = _PENDING_TTL_S) -> Tuple[bool, Optional[str]]:
	key = _make_key(scope, user_id, token)
	if key is None:
		return True, None

	try:
		if redis_client.set(key, _PENDING, nx=True, ex=ttl):
			return True, None
		value = _decode(redis_client.get(key))
	except RedisError:
		app.logger.warning("Unable to claim submission token %s", key, exc_info=True)
		return True, None

	return False, _result_of(value)


def complete_submission_token(scope: str, user_id: int, token: Optional[str],
		redirect_url: str, ttl: int = _DEFAULT_TTL_S) -> None:
	key = _make_key(scope, user_id, token)
	if key is None:
		return

	try:
		redis_client.set(key, redirect_url, ex=ttl)
	except RedisError:
		app.logger.warning("Unable to store submission token result %s", key, exc_info=True)


def release_submission_token(scope: str, user_id: int, token: Optional[str]) -> None:
	key = _make_key(scope, user_id, token)
	if key is None:
		return

	try:
		redis_client.delete(key)
	except RedisError:
		app.logger.warning("Unable to release submission token %s", key, exc_info=True)
