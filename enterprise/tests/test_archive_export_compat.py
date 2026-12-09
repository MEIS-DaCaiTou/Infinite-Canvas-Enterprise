"""Portable workflow compatibility and actual ASGI export cleanup regressions."""
from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from enterprise import db as edb
from enterprise.media.archive_stream import _replace_media_strings
from enterprise.media.zip64_stream import (
    ArchiveStreamingResponse,
    Zip64StreamEntry,
    collect_archive_media_urls,
    iter_zip64_stream,
    prepare_portable_workflow_archive,
    replace_archive_media_references,
)
from enterprise.paths import derive_development_path_roots


@pytest.fixture
def legacy_import_environment(tmp_path, monkeypatch):
    from enterprise import paths as process_paths

    roots = derive_development_path_roots(tmp_path)
    monkeypatch.setattr(process_paths, "_installed_roots", None)
    process_paths.install_path_roots_for_process(roots)
    (roots.APP_ROOT / "static").mkdir(exist_ok=True)
    import main
    assets = roots.UPLOAD_ROOT / "assets"
    (assets / "input").mkdir(parents=True)
    monkeypatch.setattr(edb, "PATH_ROOTS", roots)
    monkeypatch.setattr(edb, "DB_PATH", str(roots.DATA_ROOT / "enterprise.db"))
    monkeypatch.setattr(main, "ASSETS_DIR", str(assets))
    monkeypatch.setattr(main, "OUTPUT_INPUT_DIR", str(assets / "input"))
    return main, roots


@pytest.mark.parametrize("rewrite", [replace_archive_media_references, _replace_media_strings])
@pytest.mark.parametrize("target", ["/assets/input/new/imported.png", "/assets/output/new/imported.png"])
def test_comfy_file_tuple_and_proxy_alias_rewrite_together(rewrite, target):
    original = {
        "file": {"filename": "source.png", "subfolder": "old", "type": "output", "file_type": "output", "metadata": 7},
        "preview": "/api/view?filename=source.png&type=output&subfolder=old",
        "external": "https://example.invalid/source.png",
    }
    rewritten = rewrite(original, {"/assets/output/old/source.png": target})
    expected_type = "input" if target.startswith("/assets/input/") else "output"
    assert rewritten["file"] == {"filename": "imported.png", "subfolder": "new", "type": expected_type, "file_type": expected_type, "metadata": 7}
    assert rewritten["preview"] == target
    assert rewritten["external"] == original["external"]
    assert {ref.normalized_url for ref in collect_archive_media_urls(rewritten)} == {target}
    assert original["file"]["filename"] == "source.png"


def test_legacy_import_roundtrips_portable_aliases_and_comfy_file_tuples(legacy_import_environment):
    main, roots = legacy_import_environment
    source = roots.UPLOAD_ROOT / "assets" / "input" / "old" / "source.png"
    source.parent.mkdir()
    source.write_bytes(b"portable fixture bytes")
    aliases = [
        "/api/view?filename=source.png&type=input&subfolder=old",
        "/assets/input/old/source.png?v=2",
    ]
    nodes = [{"id": "n", "images": aliases, "file": {"filename": "source.png", "subfolder": "old", "type": "input"}}]
    prepared = prepare_portable_workflow_archive(nodes, [], upload_root=roots.UPLOAD_ROOT)
    archive_bytes = b"".join(prepared.iter_bytes())
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        assert zf.testzip() is None
        manifest = json.loads(zf.read("workflow.json"))
        assert set(manifest["resources"][0]["raw_urls"]) >= set(aliases)

    result = asyncio.run(main.import_canvas_workflow(UploadFile(io.BytesIO(archive_bytes), filename="portable.zip")))
    imported = result["nodes"][0]
    new_url = result["resource_map"][aliases[0]]
    assert imported["images"] == [new_url, new_url]
    assert {ref.normalized_url for ref in collect_archive_media_urls(imported)} == {new_url}
    new_file = roots.UPLOAD_ROOT / new_url.lstrip("/")
    assert new_file.read_bytes() == source.read_bytes()


def test_legacy_import_honors_explicit_raw_aliases(legacy_import_environment):
    main, _ = legacy_import_environment
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("workflow.json", json.dumps({
            "nodes": [{"id": "n", "image": "legacy-image-key"}], "connections": [],
            "resources": [{"url": "/assets/input/old.png", "raw_urls": ["legacy-image-key"], "archive": "resources/image.png"}],
        }))
        zf.writestr("resources/image.png", b"raw alias fixture")
    result = asyncio.run(main.import_canvas_workflow(UploadFile(io.BytesIO(archive.getvalue()), filename="legacy.zip")))
    assert result["nodes"][0]["image"] == result["resource_map"]["legacy-image-key"]
    assert result["nodes"][0]["image"].startswith("/assets/input/workflow_import_")


@pytest.mark.parametrize("termination", ["send_error", "disconnect", "cancel", "complete"])
def test_actual_streaming_response_closes_source_file(tmp_path, monkeypatch, termination):
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * (2 * 1024 * 1024))
    opened = []
    real_open = Path.open

    def track_open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        if path == source:
            opened.append(handle)
        return handle

    monkeypatch.setattr(Path, "open", track_open)
    generator = iter_zip64_stream([Zip64StreamEntry("source.bin", file_path=source, size_bytes=source.stat().st_size)])
    response = ArchiveStreamingResponse(generator)

    async def run_response():
        first_payload = asyncio.Event()

        async def receive():
            await first_payload.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and len(message.get("body", b"")) >= 1024 * 1024:
                first_payload.set()
                if termination == "send_error":
                    raise OSError("client disconnected")
                if termination == "cancel":
                    raise asyncio.CancelledError()
                await asyncio.sleep(0)

        spec = "2.3" if termination == "disconnect" else "2.4"
        if termination == "send_error":
            with pytest.raises(ClientDisconnect):
                await response({"type": "http", "asgi": {"spec_version": spec}}, receive, send)
        elif termination == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await response({"type": "http", "asgi": {"spec_version": spec}}, receive, send)
        else:
            await response({"type": "http", "asgi": {"spec_version": spec}}, receive, send)
        assert len(opened) == 1
        assert opened[0].closed
        assert generator.gi_frame is None

    asyncio.run(run_response())
    source.rename(tmp_path / "released.bin")
