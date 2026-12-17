"""Trusted, installation-wide user administration (no KB required)."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

import click

from openkb import auth_store
from openkb.auth_store import ROLES, AuthError, Role

logger = logging.getLogger(__name__)


@contextmanager
def _cli_errors() -> Iterator[None]:
    try:
        yield
    except AuthError as exc:
        raise click.ClickException(str(exc)) from None


@click.group()
def user() -> None:
    """Manage installation-wide Workbench users."""


@user.command()
@click.argument("email")
@click.option("--role", type=click.Choice(ROLES), default="viewer", show_default=True)
def add(email: str, role: Role) -> None:
    """Allow EMAIL to set a password and sign in."""
    with _cli_errors():
        added = auth_store.create_user(email, role, actor="cli")
    logger.info("Auth user added actor=cli target=%s ip=local", added.email)
    click.echo(f"Added {added.email} ({added.role}).")
    click.echo(f"Open the Workbench, enter {added.email}, and choose a password to finish setup.")


@user.command("list")
def list_command() -> None:
    """List users, roles, and password setup status."""
    with _cli_errors():
        users = auth_store.list_users()
    if not users:
        click.echo("No users configured.")
    else:
        click.echo("EMAIL\tROLE\tSTATUS\tSOURCE")
        for entry in users:
            click.echo(f"{entry.email}\t{entry.role}\t{entry.public()['status']}\t{entry.source}")


def _edit(email: str, action: str, **kwargs) -> None:
    with _cli_errors():
        entry = auth_store.edit_user(email, actor="cli", **kwargs)
    logger.info("Auth user %s actor=cli target=%s ip=local", action, entry.email)
    click.echo(f"{entry.email}: {action}.")


@user.command("role")
@click.argument("email")
@click.argument("role", type=click.Choice(ROLES))
def set_role(email: str, role: Role) -> None:
    """Change EMAIL's global role."""
    _edit(email, f"role set to {role}", role=role)


@user.command()
@click.argument("email")
def disable(email: str) -> None:
    """Disable sign-in and revoke EMAIL's sessions."""
    _edit(email, "disabled", disabled=True)


@user.command()
@click.argument("email")
def enable(email: str) -> None:
    """Allow EMAIL to sign in again."""
    _edit(email, "enabled", disabled=False)


@user.command("reset-password")
@click.argument("email")
def reset_password(email: str) -> None:
    """Revoke EMAIL's sessions and return the user to password setup."""
    _edit(email, "password reset", reset=True)


@user.command()
@click.argument("email")
def remove(email: str) -> None:
    """Disallow EMAIL and revoke its sessions."""
    _edit(email, "removed", remove=True)


def register_user_commands(cli: click.Group) -> None:
    cli.add_command(user)
