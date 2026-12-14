"""Upload work is owned by the app, not by either kind of HTTP waiter."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from openkb import add_service
from openkb.api import create_app
from openkb.api_models import AddFileItem
from openkb.cli import AddFileResult
from openkb.config import register_kb_alias

AUTH = {"Authorization": "Bearer secret"}
ADD = "/api/v1/add"
ACTIVE = f"{ADD}/active"


def _upload(name: str, content: bytes = b"test"):
    return ("files", (name, content, "text/markdown"))


@pytest.fixture
def upload_app(monkeypatch, kb_dir):
    monkeypatch.setenv("OPENKB_API_TOKEN", "secret")
    config_dir = kb_dir.parent / "isolated-config"
    monkeypatch.setattr("openkb.config.GLOBAL_CONFIG_DIR", config_dir)
    monkeypatch.setattr("openkb.config.GLOBAL_CONFIG_PATH", config_dir / "global.yaml")
    register_kb_alias("upload-kb", kb_dir)
    register_kb_alias("other-alias", kb_dir)
    return create_app()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["sse-disconnect", "json-waiter-cancel"])
async def test_accepted_upload_outlives_waiter(monkeypatch, kb_dir, upload_app, stream):
    processing = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fake_add(kb, path, name, *, bundle):
        assert kb == kb_dir
        calls.append((path.name, path.read_bytes()))
        if len(calls) == 1:
            processing.set()
            await release.wait()
            return AddFileItem(
                original_name=name, saved_path=str(path), status="added", message="ok"
            )
        return AddFileItem(original_name=name, status="failed", message="compile failed")

    monkeypatch.setattr(add_service, "_add_saved_file", fake_add)
    transport = httpx.ASGITransport(app=upload_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as observer:
        assert (await observer.get(ACTIVE, params={"kb": "upload-kb"})).status_code == 401
        initial = await observer.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)
        assert initial.status_code == 200 and initial.json() is None

        request = observer.build_request(
            "POST",
            ADD,
            data={"kb": "upload-kb", "stream": str(stream).lower()},
            files=[_upload("same.md", b"one"), _upload("same.md", b"two")],
            headers=AUTH,
        )
        body = request.read()
        request_received = False
        disconnect = asyncio.Event()
        started = asyncio.Event()
        frames = []

        async def receive():
            nonlocal request_received
            if not request_received:
                request_received = True
                return {"type": "http.request", "body": body}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                frames.append(message["body"].decode())
                if frames[-1].startswith("event: start\n"):
                    started.set()

        # ASGITransport buffers response bodies, so send http.disconnect directly.
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": ADD,
            "query_string": b"",
            "headers": [(name.lower(), value) for name, value in request.headers.raw],
        }
        waiter = asyncio.create_task(upload_app(scope, receive, send))
        try:
            await asyncio.wait_for(processing.wait(), timeout=5)
            if stream:
                await asyncio.wait_for(started.wait(), timeout=5)
                disconnect.set()
                await asyncio.wait_for(waiter, timeout=5)
            else:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(waiter, timeout=5)

            running = await observer.get(ACTIVE, params={"kb": "other-alias"}, headers=AUTH)
            assert running.status_code == 200
            snapshot = running.json()
            assert snapshot == {
                "id": snapshot["id"],
                "phase": "running",
                "started_at": snapshot["started_at"],
                "finished_at": None,
                "result": None,
                "error": None,
                "files": [
                    {"name": "same.md", "status": "processing", "message": None},
                    {"name": "same.md", "status": "pending", "message": None},
                ],
            }
            assert isinstance(snapshot["id"], str) and snapshot["id"]
            if stream:
                assert json.loads(frames[0].splitlines()[1].removeprefix("data: ")) == {
                    "endpoint": "add",
                    "kb": "upload-kb",
                    "file_count": 2,
                    "job_id": snapshot["id"],
                }
            conflict = await observer.post(
                ADD, data={"kb": "other-alias"}, headers=AUTH, files=[_upload("reject.md")]
            )
            assert conflict.status_code == 409
            deletion = await observer.post(
                "/api/v1/kb/delete",
                json={"kb": "other-alias", "confirm_name": "other-alias"},
                headers=AUTH,
            )
            assert deletion.status_code == 409
            assert sorted(p.name for p in (kb_dir / "raw").iterdir()) == ["same-1.md", "same.md"]

            # A second app must not see the running or retained job.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
            ) as separate:
                inactive = await separate.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)
                assert inactive.status_code == 200 and inactive.json() is None
        finally:
            release.set()
            if not waiter.done():
                waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            await asyncio.wait_for(upload_app.state.upload_registry.wait_for_jobs(), timeout=5)

        final = (await observer.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)).json()
        assert final["id"] == snapshot["id"]
        assert final["phase"] == "done"
        assert final["started_at"] == snapshot["started_at"]
        assert final["finished_at"] >= final["started_at"]
        assert final["error"] is None
        assert final["result"] == {"added_count": 1, "skipped_count": 0, "failed_count": 1}
        assert final["files"] == [
            {"name": "same.md", "status": "added", "message": "ok"},
            {"name": "same.md", "status": "failed", "message": "compile failed"},
        ]
        assert calls == [("same.md", b"one"), ("same-1.md", b"two")]


@pytest.mark.asyncio
async def test_terminal_error_and_retention(monkeypatch, kb_dir, upload_app):
    second_kb = kb_dir / "second"
    (second_kb / ".openkb").mkdir(parents=True)
    (second_kb / "wiki").mkdir()
    register_kb_alias("second", second_kb)
    monkeypatch.setattr(add_service, "_MAX_TERMINAL_SNAPSHOTS", 1)

    def fake_add(path, kb, *, bundle):
        if path.name == "broken.md":
            raise RuntimeError(f"read failed: {path}")
        return AddFileResult(path.name, None, "skipped", "duplicate")

    monkeypatch.setattr(add_service, "_add_for_api", fake_add)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        broken = await client.post(
            ADD, data={"kb": "upload-kb"}, files=[_upload("broken.md"), _upload("unreached.md")]
        )
        assert broken.status_code == 200
        assert [chunk.splitlines()[0] for chunk in broken.text.strip().split("\n\n")] == [
            "event: start",
            "event: uploaded",
            "event: file_start",
            "event: error",
            "event: done",
        ]
        error = (await client.get(ACTIVE, params={"kb": "upload-kb"})).json()
        assert error["phase"] == "error" and error["error"]
        assert str(kb_dir) not in json.dumps(error)
        assert error["finished_at"] >= error["started_at"]
        assert error["result"] == {"added_count": 0, "skipped_count": 0, "failed_count": 2}
        assert [item["status"] for item in error["files"]] == ["failed", "failed"]

        replacement = await client.post(
            ADD, data={"kb": "upload-kb", "stream": "false"}, files=[_upload("replacement.md")]
        )
        assert replacement.status_code == 200 and replacement.json()["skipped_count"] == 1
        retained = (await client.get(ACTIVE, params={"kb": "other-alias"})).json()
        assert retained["id"] != error["id"]
        assert retained["phase"] == "done"
        assert retained["files"] == [
            {"name": "replacement.md", "status": "skipped", "message": "duplicate"}
        ]

        response = await client.post(ADD, data={"kb": "second"}, files=[_upload("second.md")])
        assert response.status_code == 200
        assert (await client.get(ACTIVE, params={"kb": "upload-kb"})).json() is None
        assert (await client.get(ACTIVE, params={"kb": "second"})).json()["phase"] == "done"
        monkeypatch.setattr(add_service, "_TERMINAL_TTL_SECONDS", 0)
        assert (await client.get(ACTIVE, params={"kb": "second"})).json() is None


@pytest.mark.asyncio
async def test_delete_blocks_upload_and_forgets_snapshot(monkeypatch, kb_dir, upload_app):
    from openkb import api_kbs_router

    def fake_add(path, kb, *, bundle):
        return AddFileResult(path.name, None, "skipped", "duplicate")

    monkeypatch.setattr(add_service, "_add_for_api", fake_add)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_run = api_kbs_router.run_in_threadpool

    async def gate_delete(fn, *args, **kwargs):
        if fn is api_kbs_router.delete_kb:
            entered.set()
            await release.wait()
        return await real_run(fn, *args, **kwargs)

    monkeypatch.setattr(api_kbs_router, "run_in_threadpool", gate_delete)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        upload = {"kb": "upload-kb", "stream": "false"}
        first = await client.post(ADD, data=upload, files=[_upload("first.md")])
        assert first.status_code == 200
        assert (await client.get(ACTIVE, params=upload)).json()["phase"] == "done"

        deletion = asyncio.create_task(
            client.post("/api/v1/kb/delete", json={"kb": "upload-kb", "confirm_name": "upload-kb"})
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            rejected = await client.post(ADD, data=upload, files=[_upload("blocked.md")])
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["code"] == "kb_deleting"
        finally:
            release.set()
            deleted = await asyncio.wait_for(deletion, timeout=5)
        assert deleted.status_code == 200, deleted.text
        assert not kb_dir.exists()

        (kb_dir / ".openkb").mkdir(parents=True)
        (kb_dir / "wiki").mkdir()
        register_kb_alias("upload-kb", kb_dir)
        fresh = await client.get(ACTIVE, params=upload)
        assert fresh.status_code == 200 and fresh.json() is None
        assert (await client.post(ADD, data=upload, files=[_upload("new.md")])).status_code == 200
