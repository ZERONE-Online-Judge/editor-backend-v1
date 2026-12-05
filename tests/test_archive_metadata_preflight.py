import io
import struct
import zipfile

import pytest
from fastapi import HTTPException

from app import packages
from tests.test_zip_safety import archive, zip64


@pytest.mark.parametrize("kind", ["understated_count", "zip64_count", "zip64_size", "nul"])
def test_import_metadata_is_bounded_before_zipinfo(monkeypatch, kind):
    if kind == "understated_count":
        data = bytearray(archive(tuple(str(i) for i in range(15001))))
        struct.pack_into("<HH", data, len(data) - 22 + 8, 1, 1)
    elif kind == "nul":
        data = bytearray(archive(("name",)))
        data[data.index(b"PK\x01\x02") + 47] = 0
    else:
        data = zip64(archive(), count=15001 if kind == "zip64_count" else 2,
                     directory_size=20_000_001 if kind == "zip64_size" else None,
                     declared32_count=1)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **kw: pytest.fail("Allocating parser reached"))
    with pytest.raises(HTTPException) as error:
        packages.checked_archive(io.BytesIO(data))
    assert error.value.status_code == 400
    assert error.value.detail["code"] == "invalid_archive"
