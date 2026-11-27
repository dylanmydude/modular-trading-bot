"""Environment-backed authentication and role authorisation."""

from __future__ import annotations

from hmac import compare_digest

from pydantic import SecretStr

from app.application.models.management import AuthenticatedActor, ManagementRole


class ManagementAuthenticator:
    """Authenticate opaque environment-supplied bearer tokens."""

    def __init__(
        self,
        *,
        read_token: SecretStr | None,
        operator_token: SecretStr | None,
        read_actor: str,
        operator_actor: str,
    ) -> None:
        self._read_token = None if read_token is None else read_token.get_secret_value()
        self._operator_token = (
            None if operator_token is None else operator_token.get_secret_value()
        )
        self._read_actor = read_actor
        self._operator_actor = operator_actor

    @property
    def configured(self) -> bool:
        """Return whether distinct non-empty credentials are available."""
        return bool(
            self._read_token
            and self._operator_token
            and self._read_token != self._operator_token
        )

    def authenticate(self, credential: str) -> AuthenticatedActor | None:
        """Return an actor for an exact token match without timing-sensitive equality."""
        if not self.configured or not credential:
            return None
        assert self._operator_token is not None
        assert self._read_token is not None
        if compare_digest(credential, self._operator_token):
            return AuthenticatedActor(self._operator_actor, ManagementRole.OPERATOR)
        if compare_digest(credential, self._read_token):
            return AuthenticatedActor(self._read_actor, ManagementRole.READ)
        return None


__all__ = [
    "AuthenticatedActor",
    "ManagementAuthenticator",
    "ManagementRole",
]
