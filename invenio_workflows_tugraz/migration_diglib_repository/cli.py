# SPDX-FileCopyrightText: 2025-2026 Graz University of Technology.
# SPDX-License-Identifier: MIT

"""CLI for migrating diglib to repository."""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from time import sleep
from typing import Literal
from xml.etree import ElementTree as ET

from click import BOOL
from click import Path as ClickPath
from click import group, option, secho
from flask.cli import with_appcontext
from invenio_access.permissions import system_identity
from invenio_alma.proxies import current_alma
from invenio_alma.services.errors import AlmaAPIError
from invenio_catalogue_marc21.proxies import current_catalogue_marc21
from invenio_pidstore.models import PersistentIdentifier
from invenio_rdm_records.services.errors import ValidationErrorWithMessageAsList
from invenio_records_marc21 import (
    Marc21Metadata,
    convert_marc21xml_to_json,
    create_record,
)
from invenio_records_marc21.proxies import current_records_marc21
from sqlalchemy.exc import NoResultFound

from .convert import MabToMarc21

type PID = str


def wait() -> None:
    """Wait."""
    response = input("Are you ready to proceed? (yes/no): ")
    while response.lower().strip() not in ["yes", "y"]:
        if response in ["no", "n"]:
            response = input("Please fix the issue and try again. Ready? (yes/no): ")
        else:
            response = input("Please answer 'yes' or 'no': ")


@dataclass(frozen=True, slots=True)
class Config:
    """Runtime configuration collected from the command line flags."""

    is_production: bool = False
    is_publisher: bool = False
    is_single: bool = False


def with_config[**P, R](func: Callable[..., R]) -> Callable[P, R]:
    """Add the config flags to a click command and inject a ``Config``.

    The decorated function receives a single ``config: Config`` parameter
    instead of the three individual flags.
    """

    @option("--is-production", type=BOOL, is_flag=True, default=False)
    @option("--is-publisher", type=BOOL, is_flag=True, default=False)
    @option("--is-single", type=BOOL, is_flag=True, default=False)
    @wraps(func)
    def wrapper(
        *args: P.args,
        is_production: bool,
        is_publisher: bool,
        is_single: bool,
        **kwargs: P.kwargs,
    ) -> R:
        config = Config(
            is_production=is_production,
            is_publisher=is_publisher,
            is_single=is_single,
        )
        return func(*args, config=config, **kwargs)

    return wrapper


def process_id(  # noqa: C901 PLR0915 PLR0917 PLR0912
    input_file: Path,
    directory_files: Path,
    directory_ids: Path,
    root_id: PID = "",
    parent_id: PID = "",
    publisher: str = "",
    publication_year: str = "",
    file_access: Literal["public", "restricted"] = "restricted",
    *,
    config: Config,
) -> PID:
    """Process id."""
    records_service = current_catalogue_marc21.records_service
    alma_sru_service = current_alma._alma_sru_service  # noqa: SLF001

    # is single is not the standard way of using this migration
    if config.is_single:
        records_service = current_records_marc21.records_service

    tree = ET.parse(input_file)  # noqa: S314
    root = tree.getroot()

    metadata = Marc21Metadata()
    convert = MabToMarc21(
        metadata,
        publisher,
        publication_year,
        is_production=config.is_production,
        is_publisher=config.is_publisher,
    )

    try:
        convert.convert(root, metadata)
    except Exception as error:  # noqa: BLE001
        secho(f"process_id input_file: {input_file}", fg="yellow")
        secho(f"error: {error}", fg="red")
        sys.exit()

    # if there exists a digital_object_identifier (doi), isbn or ac number which
    # can be used to get metadata from alma please use that metadata, otherwise
    # ignore that path and use the converted metadata
    try:
        if convert.digital_object_identifier != "":
            metadata_xml = alma_sru_service.get_record(
                search_value=convert.digital_object_identifier,
                search_key="digital_object_identifier",
            )

            metadata = Marc21Metadata(json=convert_marc21xml_to_json(metadata_xml))

            if config.is_publisher:
                # the record from alma doesn't contain the $$q subfield
                metadata.emplace_datafield("024.7..q", value="tugraz-publisher")

        elif convert.ac_number != "":
            metadata_xml = alma_sru_service.get_record(
                search_value=convert.isbn,
                search_key="other_system_number",
            )
            metadata = Marc21Metadata(json=convert_marc21xml_to_json(metadata_xml))

            if config.is_publisher:
                # the record from alma doesn't contain the $$q subfield
                metadata.emplace_datafield("024.7..q", value="tugraz-publisher")

        elif convert.isbn != "":
            metadata_xml = alma_sru_service.get_record(
                search_value=convert.isbn,
                search_key="isbn",
            )

            metadata = Marc21Metadata(json=convert_marc21xml_to_json(metadata_xml))

            if config.is_publisher:
                # the record from alma doesn't contain the $$q subfield
                metadata.emplace_datafield("024.7..q", value="tugraz-publisher")

        elif len(convert.fields_not_found) > 0:
            for msg in convert.fields_not_found:
                secho(msg, fg="red")
            sys.exit()

    except AlmaAPIError:

        pass

    level_directory_base = (
        directory_files / convert.directory_name
        if convert.directory_name
        else directory_files
    )

    file_paths: list[Path] = []
    if convert.filename:
        base = (
            directory_files
            if convert.resource_type == "issue"
            else level_directory_base
        )
        file_path = base / f"{convert.filename}.pdf"

        while not file_path.exists():
            secho(
                f"file path: {file_path} doesn't exists, look input_file: {input_file}",
                fg="yellow",
            )
            wait()

        file_paths.append(file_path)

    # only the root node in openlib has the access setting, all child notes have
    # to inherit it
    if convert.access != "N/A":
        file_access = convert.access

    data = {
        "metadata": metadata.json["metadata"],
        "pids": {
            "odi": {
                "provider": "legacy",
                "identifier": input_file.stem,
            },
        },
        "files": {"enabled": bool(file_paths)},
        "access": {
            "files": file_access,
            "record": "public",
        },
        "catalogue": {
            "root": root_id,
            "parent": parent_id,
            "children": [],
        },
        "children": [],
    }

    if config.is_single:
        del data["catalogue"]
        del data["children"]

    try:
        draft = create_record(
            service=records_service,
            data=data,
            file_paths=file_paths,
            identity=system_identity,
            do_publish=False,
        )

    except ValidationErrorWithMessageAsList:
        pid = PersistentIdentifier.get(pid_type="odi", pid_value=input_file.stem)

        try:
            tmp_draft = records_service.draft_cls.get_record(pid.object_uuid)
            draft = records_service.edit(system_identity, tmp_draft.pid.pid_value)
        except NoResultFound:
            record = records_service.record_cls.get_record(pid.object_uuid)
            draft = records_service.edit(system_identity, record.pid.pid_value)

        records_service.update_draft(system_identity, draft.id, data)

    except Exception as error:
        secho(f"error: {error} process_id input_file: {input_file}", fg="red")
        raise error from error

    # TODO:
    # validate draft, if it doesn't validate rollback the current import session

    root_id = root_id or draft.id
    parent_id = draft.id

    for child_id in convert.children_ids:
        child_filename = directory_ids / f"{child_id}.xml"
        process_id(
            child_filename,
            level_directory_base,
            directory_ids,
            root_id,
            parent_id,
            convert.publisher,
            convert.year,
            file_access,
            config=config,
        )

    # TODO: set the custom publisher doi in pidstore_pid to registered, then the publish should update the url automatically
    sleep(1)

    # do this only in is_production. locally please not, because otherwise testing
    # would not be possible anymore
    if config.is_production:
        pid = PersistentIdentifier.get(pid_type="publ", pid_value=convert.doi)
        # with this hack it is possible to update the dois on datacite directly.
        # normally the pid status would be "N" which says to the provider please
        # register it, but that part would fail since the doi is registered
        # already, but with "R" it says please update me, and we want this!
        pid.status = "R"

    try:
        record = records_service.publish(system_identity, draft.id)
        secho(f"record {record.id} is published", fg="green")
        return record.id
    except ValidationErrorWithMessageAsList as error:
        secho(f"validation error: {error.messages}", fg="red")
        sys.exit()


@group("migration")
@with_appcontext
def migration_group() -> None:
    """CLI."""


@migration_group.command("import")
@option("--input-file", type=ClickPath(file_okay=True, dir_okay=False, path_type=Path))
@option(
    "--directory-files",
    type=ClickPath(file_okay=False, dir_okay=True, path_type=Path),
)
@option(
    "--directory-ids",
    type=ClickPath(file_okay=False, dir_okay=True, path_type=Path),
)
@option(
    "--base",
    type=ClickPath(file_okay=False, dir_okay=True, path_type=Path),
    default=None,
)
@with_config
def import_from_diglib(
    input_file: Path,
    directory_files: Path,
    directory_ids: Path,
    base: Path,
    config: Config,
) -> None:
    """Import from diglib."""
    if base:
        filename = list(base.parts)[-1]
        input_file = base / f"{filename}.xml"
        directory_ids = base
        directory_files = base

    record_id = process_id(
        input_file,
        directory_files,
        directory_ids,
        config=config,
    )
    secho(
        f"input_file {input_file} successfully imported to record: {record_id}",
        fg="green",
    )
