"""The QGIS side of streamed imagery: asking the API for grants, and reading project files.

Runs against the QGIS stubs. The API is replaced by a function; nothing touches a network.
"""

from __future__ import annotations

import zipfile
from types import SimpleNamespace

import pytest

from qgis_label_client import imagerystream
from qgis_label_client.core.assets import SignedAsset
from qgis_label_client.core.errors import BackendError
from qgis_label_client.core.streaming import (
    AssetRef,
    NotFoundError,
    NotPermittedError,
    NotSignedInError,
    UpstreamFailedError,
)

REF = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a212", "visual")


@pytest.fixture
def streaming(monkeypatch):
    monkeypatch.setattr(imagerystream.auth, "master_password_ready", lambda prompt=True: True)
    instance = imagerystream.ImageryStreaming(SimpleNamespace())
    instance._identity = imagerystream._Identity(
        base_url="https://api.example.org",
        authcfg="abc1234",
        account="analyst@example.org",
        signed_urls_path="v1/imagery/signed-urls",
        catalog_path="v1/imagery/catalog",
    )
    return instance


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (BackendError("HTTP 401", status=401), NotSignedInError),
        (BackendError("HTTP 403: imagery access is not granted", status=403), NotPermittedError),
        (BackendError("HTTP 404", status=404), NotFoundError),
        (BackendError("Signed-URL response contained no usable assets."), NotFoundError),
        (BackendError("Request to https://api.example.org failed: timed out"), UpstreamFailedError),
        (BackendError("HTTP 503", status=503), UpstreamFailedError),
    ],
)
def test_api_answers_become_the_right_stream_errors(streaming, monkeypatch, error, expected):
    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", refuse)
    with pytest.raises(expected):
        streaming._sign(REF)


def test_a_locked_password_store_is_never_prompted_from_a_worker(streaming, monkeypatch):
    asked: list[bool] = []

    def ready(prompt=True):
        asked.append(prompt)
        return False

    def fetch(*_args, **_kwargs):
        pytest.fail("no request may be made without the password store")

    monkeypatch.setattr(imagerystream.auth, "master_password_ready", ready)
    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", fetch)
    with pytest.raises(NotSignedInError):
        streaming._sign(REF)
    assert asked == [False]


def test_a_grant_is_the_matching_asset_with_its_storage_identity(streaming, monkeypatch):
    seen: dict = {}

    def fetch(_base_url, _path, _authcfg, **kwargs):
        seen.update(kwargs)
        asset = SignedAsset(
            capture_id=REF.capture_id.upper(),
            stac_id="SCENE",
            role="visual",
            url="https://storage.example/v.tif?X-Goog-Signature=secret",
            gs_uri="gs://bucket/v.tif",
        )
        return [asset], None

    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", fetch)
    grant = streaming._sign(REF)
    assert grant.identity == "gs://bucket/v.tif"
    assert grant.lifetime_s == imagerystream.SIGNED_URL_TTL_S
    assert seen["capture_ids"] == [REF.capture_id] and seen["asset"] == "visual"
    assert "secret" not in repr(grant)


def test_nobody_signed_in_means_no_request():
    with pytest.raises(NotSignedInError):
        imagerystream.ImageryStreaming(SimpleNamespace())._sign(REF)


def test_project_files_are_read_whether_zipped_or_not(tmp_path):
    plain = tmp_path / "plain.qgs"
    plain.write_text("<qgis>plain</qgis>", encoding="utf-8")
    zipped = tmp_path / "zipped.qgz"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("zipped.qgs", "<qgis>zipped</qgis>")
    assert imagerystream._project_text(str(plain)) == "<qgis>plain</qgis>"
    assert imagerystream._project_text(str(zipped)) == "<qgis>zipped</qgis>"
    assert imagerystream._project_text(str(tmp_path / "missing.qgz")) == ""
    assert imagerystream._project_text("") == ""
