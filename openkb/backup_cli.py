"""Click commands for portable KB and installation backups."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import click

from openkb.backup import (
    BACKUP_SUFFIX,
    BackupError,
    BackupPassphraseRequired,
    _backup_name,
    create_backup,
    restore_backup,
    verify_backup,
)
from openkb.backup_bundle import (
    FullRestoreResult,
    create_full_backup,
    read_backup_info,
    restore_full_backup,
    verify_full_backup,
)

_ARCHIVE_PATH = click.Path(exists=True, dir_okay=False, path_type=Path)
_DIRECTORY_PATH = click.Path(file_okay=False, path_type=Path)


def _passphrase(env_var: str | None) -> str | None:
    if env_var is None:
        return None
    value = os.environ.get(env_var)
    if not value:
        raise click.ClickException(
            f"Passphrase environment variable {env_var!r} is unset or empty."
        )
    return value


def _prompt(*, confirm: bool = False) -> str:
    return click.prompt("Backup passphrase", hide_input=True, confirmation_prompt=confirm)


def _warning(message: str) -> None:
    click.echo(f"Warning: {message}", err=True)


def _print_omitted(records: list[dict], *, scope: str = "") -> None:
    for item in records:
        _warning(f"excluded {scope}{item['path']!r}: {item['reason']}")


def _print_bundle_restore(result: FullRestoreResult) -> None:
    for kb in result.restored_kbs:
        click.echo(f"Restored knowledge base {kb.name!r} to {kb.kb_dir}.")
        for warning in kb.warnings:
            _warning(f"{kb.name}: {warning}")
    for item in result.skipped_kbs:
        _warning(f"skipped KB {item['name']!r} ({item['path']}): {item['reason']}")
    for label, applied in (
        ("Global settings", result.global_keys_applied),
        ("Global .env keys", result.env_keys_applied),
        ("Global skills entries", result.skills_applied),
    ):
        if applied:
            click.echo(f"{label} restored: {', '.join(applied)}.")
    if result.users_applied:
        click.echo(
            "Workbench accounts restored. Sign in again with the restored account credentials."
        )
    for warning in result.warnings:
        _warning(warning)
    click.echo(
        f"Installation restore complete: {len(result.restored_kbs)} KB(s) restored, "
        f"{len(result.skipped_kbs)} skipped."
    )


def register_backup_commands(cli: click.Group) -> None:
    """Attach the backup commands to the root CLI."""

    @cli.command("backup")
    @click.option("-o", "--output", type=click.Path(dir_okay=False, path_type=Path))
    @click.option("--all", "all_kbs", is_flag=True, help="Back up all KBs and global state.")
    @click.option("--no-secrets", is_flag=True, help="Omit credential files.")
    @click.option("--allow-partial", is_flag=True, help="Skip and report unreadable paths.")
    @click.option("--passphrase-env", metavar="VAR", help="Read the passphrase from VAR.")
    @click.pass_context
    def backup_cmd(
        ctx: click.Context,
        output: Path | None,
        all_kbs: bool,
        no_secrets: bool,
        allow_partial: bool,
        passphrase_env: str | None,
    ) -> None:
        """Back up the active KB or the whole installation to a portable ZIP."""
        from openkb.cli import _find_kb_dir

        try:
            kb_dir = None if all_kbs else _find_kb_dir(ctx.obj.get("kb_dir_override"))
            if kb_dir is None and not all_kbs:
                raise click.ClickException("No knowledge base found. Run `openkb init` first.")
            name = "openkb-full" if kb_dir is None else _backup_name(kb_dir)
            if output is None:
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                parent = Path.cwd()
                if kb_dir is not None and parent.resolve().is_relative_to(kb_dir.resolve()):
                    parent = kb_dir.resolve().parent
                output = parent / f"{name}-{timestamp}{BACKUP_SUFFIX}"

            def create(passphrase: str | None) -> dict:
                assert output is not None
                if kb_dir is None:
                    return create_full_backup(
                        output,
                        include_secrets=not no_secrets,
                        allow_partial=allow_partial,
                        passphrase=passphrase,
                    )
                return create_backup(
                    kb_dir,
                    output,
                    name=name,
                    include_secrets=not no_secrets,
                    allow_partial=allow_partial,
                    passphrase=passphrase,
                )

            passphrase = None if no_secrets else _passphrase(passphrase_env)
            try:
                manifest = create(passphrase)
            except BackupPassphraseRequired:
                manifest = create(_prompt(confirm=True))
            click.echo(f"Backup written to {output.absolute()} ({output.stat().st_size:,} bytes).")
        except (ValueError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
        if manifest["includes_secrets"]:
            click.echo(
                "WARNING: This archive includes encrypted credentials. "
                "Keep it and its passphrase safe.",
                err=True,
            )
        if all_kbs:
            for kb in manifest["kbs"]:
                click.echo(f"Backed up KB {kb['name']!r} from {kb['source_path']}.")
                _print_omitted(kb["skipped"], scope=f"KB {kb['name']!r} ")
            for kb in manifest["skipped"]:
                _warning(f"skipped KB {kb['name']!r} ({kb['path']}): {kb['reason']}")
            _print_omitted(manifest["global"]["skipped"], scope="global ")
        else:
            _print_omitted(manifest["skipped"])

    @cli.command("restore")
    @click.argument("archive", type=_ARCHIVE_PATH)
    @click.option("--name", help="Name for a restored single KB.")
    @click.option("--path", type=_DIRECTORY_PATH, help="Absolute destination for a single KB.")
    @click.option("--root", type=_DIRECTORY_PATH, help="Destination KB root for a bundle.")
    @click.option("--skip-existing", is_flag=True, help="Skip conflicting KBs in a bundle.")
    @click.option(
        "--overwrite-global", is_flag=True, help="Replace conflicting global state from a bundle."
    )
    @click.option("--passphrase-env", metavar="VAR", help="Read the passphrase from VAR.")
    @click.option("--skip-secrets", is_flag=True, help="Restore without encrypted credentials.")
    def restore_cmd(
        archive: Path,
        name: str | None,
        path: Path | None,
        root: Path | None,
        skip_existing: bool,
        overwrite_global: bool,
        passphrase_env: str | None,
        skip_secrets: bool,
    ) -> None:
        """Restore a KB or whole installation from ARCHIVE."""
        try:
            bundle = read_backup_info(archive)["kind"] == "bundle"
            if bundle and (name is not None or path is not None):
                raise click.UsageError(
                    "--name and --path are only for single-KB archives; use --root for a bundle."
                )
            if not bundle and (root is not None or skip_existing or overwrite_global):
                raise click.UsageError(
                    "--root, --skip-existing and --overwrite-global require a bundle."
                )
            passphrase = None if skip_secrets else _passphrase(passphrase_env)
            if bundle:

                def restore(passphrase: str | None) -> FullRestoreResult:
                    return restore_full_backup(
                        archive,
                        root=root,
                        passphrase=passphrase,
                        skip_secrets=skip_secrets,
                        skip_existing=skip_existing,
                        overwrite_global=overwrite_global,
                    )

                try:
                    full_result = restore(passphrase)
                except BackupPassphraseRequired:
                    full_result = restore(_prompt())
                _print_bundle_restore(full_result)
                return
            try:
                result = restore_backup(
                    archive, name=name, path=path, passphrase=passphrase, skip_secrets=skip_secrets
                )
            except BackupPassphraseRequired:
                result = restore_backup(archive, name=name, path=path, passphrase=_prompt())
        except BackupError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Restored knowledge base {result.name!r} to {result.kb_dir}.")
        for warning in result.warnings:
            _warning(warning)

    @cli.command("backup-info")
    @click.argument("archive", type=_ARCHIVE_PATH)
    @click.option("--verify", is_flag=True, help="Verify ZIP CRCs and SHA-256 hashes.")
    @click.option(
        "--passphrase-env", metavar="VAR", help="Also verify credential decryption using VAR."
    )
    def backup_info_cmd(archive: Path, verify: bool, passphrase_env: str | None) -> None:
        """Print the manifest of ARCHIVE without restoring it."""
        if passphrase_env and not verify:
            raise click.UsageError("--passphrase-env requires --verify.")
        try:
            info = read_backup_info(archive)
            manifest = info["manifest"]
            if verify:
                verify_archive = verify_full_backup if info["kind"] == "bundle" else verify_backup
                manifest = verify_archive(archive, passphrase=_passphrase(passphrase_env))
        except BackupError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(json.dumps(manifest, indent=2))
        if verify:
            note = (
                " (encrypted credential decryption not checked)"
                if manifest["includes_secrets"] and not passphrase_env
                else ""
            )
            click.echo(f"Backup verified{note}.", err=True)
