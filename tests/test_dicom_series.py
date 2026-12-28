"""DICOM series of library files: the routes and bodies, mocked."""

import json

import httpx

from unitlab import UnitlabClient


def test_create_and_dry_run_send_the_files_and_the_folder():
    requests = []

    def handler(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"created": [], "existing": [], "skipped": []})

    client = UnitlabClient(api_key="key", api_url="http://testserver")
    client._api.client.close()
    client._api.client = httpx.Client(
        base_url="http://testserver", transport=httpx.MockTransport(handler)
    )
    client.assets.create_dicom_series(["a", "b"], folder="f")
    client.assets.create_dicom_series(["a", "b"], dry_run=True)

    assert requests == [
        (
            "/api/sdk/data-assets/dicom-series/",
            {"asset_ids": ["a", "b"], "folder_id": "f"},
        ),
        ("/api/sdk/data-assets/dicom-series/preview/", {"asset_ids": ["a", "b"]}),
    ]
