from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace

from libs.apk_capture import captured_metadata


async def test_live_gateway_is_scoped_to_recording_and_drops_sensitive_data(tmp_path, monkeypatch):
    path = tmp_path / 'observed.har'
    monkeypatch.setenv('QD_CAPTURE_HAR_PATH', str(path))
    start = time.time() - 10
    session = SimpleNamespace(created_at=start, recording=True)

    def entry(seconds, url):
        return {'startedDateTime': datetime.fromtimestamp(start + seconds, timezone.utc).isoformat(),
                'time': 5, 'request': {'method': 'POST', 'url': url, 'postData': {'text': 'private body'}},
                'response': {'status': 201, 'content': {'mimeType': 'application/json', 'text': 'private reply'}}}

    observed = entry(1, 'https://example.org/checkin')
    path.write_text(json.dumps({'log': {'entries': [entry(-1, 'https://example.org/previous-lease'), observed,
        observed, entry(2, 'https://example.org/skip?private=true')]}}))
    assert await captured_metadata(session) == [{'method': 'POST', 'url': 'https://example.org/checkin',
        'status': 201, 'duration_ms': 5, 'mime': 'application/json'}]
    assert not await captured_metadata(session)
    session._capture_from = start + 4
    path.write_text(json.dumps({'log': {'entries': [observed, entry(3, 'https://example.org/paused'),
                                                     entry(5, 'https://example.org/current')]}}))
    assert [f['url'] for f in await captured_metadata(session)] == ['https://example.org/current']


async def test_changed_device_pin_rejects_previously_saved_macro(tmp_path, monkeypatch):
    import hashlib
    import pytest
    from libs.apk_artifacts import replay_approved_package

    original = hashlib.sha256(b'original bundle').hexdigest()
    replacement = hashlib.sha256(b'replacement bundle').hexdigest()
    (tmp_path / f'{original}.apk').write_bytes(b'replacement bundle')
    monkeypatch.setenv('QD_APK_ARTIFACT_DIR', str(tmp_path))
    monkeypatch.setenv('QD_APK_ALLOWED_SHA256', replacement)
    with pytest.raises(ValueError, match='摘要已改变'):
        await replay_approved_package({'device_apk': {'sha256': original, 'bundle_kind': 'apk', 'expected_text': '完成'},
                                      'steps': [{'type': 'tap', 'nx': 0.5, 'ny': 0.4}]}, {})
