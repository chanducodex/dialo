"""Multipart parsing that keeps the upload in memory.

Starlette's parser spools uploads over 1 MiB to a temporary file. Audio must never touch disk, and the
request body is already capped well below memory concerns, so the spool threshold is raised above it.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from starlette.datastructures import FormData, Headers
from starlette.formparsers import MultiPartException, MultiPartParser

from .errors import AdapterError

MAX_TEXT_FIELD_BYTES = 64 * 1024
MAX_FIELDS = 20


class InMemoryMultiPartParser(MultiPartParser):
    spool_max_size = 256 * 1024 * 1024


async def parse_upload(headers: Headers, stream: AsyncGenerator[bytes, None]) -> FormData:
    parser = InMemoryMultiPartParser(
        headers, stream, max_files=1, max_fields=MAX_FIELDS, max_part_size=MAX_TEXT_FIELD_BYTES
    )
    try:
        return await parser.parse()
    except MultiPartException as exc:
        raise AdapterError(400, "invalid_multipart", exc.message) from None
