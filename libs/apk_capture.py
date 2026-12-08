"""Read only allowlisted gateway metadata from the current exclusive device session."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit


async def captured_metadata(session):
    raw_path = os.getenv('QD_CAPTURE_HAR_PATH')
    if not raw_path:
        return []
    if not hasattr(session, '_capture_lock'):
        session._capture_lock = asyncio.Lock()
    async with session._capture_lock:
        floor = getattr(session, '_capture_from', session.created_at)
        old = getattr(session, '_capture_keys', set())
        stamp = getattr(session, '_capture_stamp', None)
        path = Path(raw_path)
        def load():
            new_stamp = path.stat().st_mtime_ns
            if new_stamp == stamp:
                return None
            with path.open('rb') as inp:
                raw = inp.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                return None
            items = json.loads(raw)['log']['entries']
            now = time.time()
            seen, flows = set(), []
            for entry in items[-1000:]:
                start = entry['startedDateTime']
                request = entry['request']
                response = entry['response']
                if not isinstance(start, str) or not isinstance(request, dict) or not isinstance(response, dict):
                    continue
                url = urlsplit(request.get('url', ''))
                if (url.scheme not in ('https', 'http') or not url.hostname or url.username is not None
                        or url.password is not None or url.query or url.fragment):
                    continue  # The approved gateway never includes credentials or query parameters.
                when = datetime.fromisoformat(start.replace('Z', '+00:00')).timestamp()
                if not floor <= when <= now or not isinstance(response['status'], int) or not 100 <= response['status'] <= 599:
                    continue
                key = (start, request['method'], request['url'])
                if key not in seen and key not in old:
                    flows.append({'method': key[1], 'url': key[2], 'status': response['status'],
                                  'duration_ms': entry.get('time'), 'mime': response.get('content', {}).get('mimeType')})
                seen.add(key)
            return new_stamp, seen, flows
        try:
            update = await asyncio.to_thread(load)
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            return []
        if not update or not session.recording or floor != getattr(session, '_capture_from', session.created_at):
            return []
        session._capture_stamp, session._capture_keys, flows = update
        return flows
