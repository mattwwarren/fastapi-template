"""Deny operator requests until the dedicated authentication service exists."""

from typing import NoReturn

from fastapi import HTTPException, status


def operator_access_denied() -> NoReturn:
    """Raise the stable F2 refusal used by the operator contract."""
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Operator access denied",
    )


async def require_operator() -> NoReturn:
    """Reject all requests until F4 provides verified operator sessions."""
    operator_access_denied()
