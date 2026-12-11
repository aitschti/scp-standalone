import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.parse
import requests
from requests.adapters import HTTPAdapter
import base64
import hashlib
import re
import os
import time
import json
import socket
import logging
import argparse

# For the uptime in /proxy/health
START_TIME = time.time()

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Global session for connection reuse
_global_session = requests.Session()

# Change connection pool size to handle more concurrent requests (default: 10)
adapter = HTTPAdapter(pool_connections=30, pool_maxsize=30)
_global_session.mount('https://', adapter)
_global_session.mount('http://', adapter)

class _SourceIPAdapter(HTTPAdapter):
    """HTTPAdapter that opens every connection from one local address (--source-ip).

    For machines with several network interfaces, e.g. LAN plus VPN, to pick the one that talks to Stripchat.
    """
    def __init__(self, source_ip, **kwargs):
        # Set before super().__init__, which already creates the pool manager
        self._source_address = (source_ip, 0)
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs['source_address'] = self._source_address
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # Also with --proxy, the connection to the proxy starts from this address
        proxy_kwargs.setdefault('source_address', self._source_address)
        return super().proxy_manager_for(proxy, **proxy_kwargs)

# Headers for browser-like requests
FORWARD_HEADERS = {
    'Referer': 'https://stripchat.com/',
    'Origin': 'https://stripchat.com',
    'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.7922.138 Safari/537.36",
    'Accept': '*/*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
    'Keep-Alive': 'timeout=30, max=1000',
    'DNT': '1',
}

# API Endpoints
API_ENDPOINT_MODEL_WITH_ID = "https://stripchat.com/api/front/v2/models/{}/cam"
API_ENDPOINT_USERID = "https://stripchat.com/api/front/users/user-ids/{}"

# M3U8 URL Template (domain, stream name, stream name, "_auto" or "")
M3U8_URL = "https://edge-hls.{}/hls/{}/master/{}{}.m3u8"

# CDN domains, tried in this order with --cdn auto (some are blocked in some countries)
CDN_DOMAINS = {
    'com': 'doppiocdn.com',
    'net': 'doppiocdn.net',
    'org': 'doppiocdn.org',
    'media': 'doppiocdn.media',
}

# Global flag for using best quality playlist
_use_best = False

# Announce the audio as a separate rendition (--split-audio, for inputstream.adaptive)
_split_audio = False

# CDN choice from --cdn and the last domain that worked in auto mode
_cdn_choice = 'auto'
_cdn_working = None

# Tunables
REQUEST_TIMEOUT = 5
MAX_FETCH_RETRIES = 3
CHUNK_SIZE = 64 * 1024

# Global cache for init segments
_init_cache = {}

# Last segments for --split-audio: ISA asks for every segment twice (video and audio),
# so the second request is served from here instead of the CDN
_segment_cache = {}
_segment_pending = {}
_segment_lock = threading.Lock()
# Off with --no-segment-cache (for comparison tests)
_segment_cache_on = True
SEGMENT_CACHE_SIZE = 8

# When a variant playlist disappears (--no-stream-check turns this off): ask the API what happened.
# Public again: follow the new playlist. Group show, private or offline: tell the player the stream ended.
_stream_check = True
_status_cache = {}      # model id -> (time, status, is_live, stream name)
STATUS_TTL = 10         # players ask every 2 s, for video and audio, so keep the answer a moment
_variant_moves = {}     # requested variant URL -> new upstream URL plus sequence numbers to continue from
_variant_state = {}     # requested variant URL -> (media sequence, segments, discontinuity sequence) last served
_move_lock = threading.Lock()
_gone_quiet = {}        # requested variant URL -> time of the last check that found nothing to do

# Global flag to halt requests after key fault detection
_key_fault_detected = False

# Global variable for the stream M3U8 URL (default if username provided at startup)
_stream_m3u8_url = None

# Global cache for username -> M3U8 URL (with timestamp for TTL)
_username_m3u8_cache = {}
CACHE_TTL_SECONDS = 30  # 30 seconds

# Global cache for pkey and pdkey (read once at startup from keys.txt)
_pkey = None
_pdkey = None

def _get_pkey():
    """Return the cached pkey (loaded at startup)."""
    return _pkey

def _get_pdkey():
    """Return the cached pdkey (loaded at startup)."""
    return _pdkey

def _pad_b64(s: str) -> str:
    if not s:
        return s
    return s + ("=" * ((4 - len(s) % 4) % 4))

def _mouflon_decrypt_b64(encrypted_b64: str, key: str) -> str:
    if not encrypted_b64:
        return ""
    try:
        data = base64.b64decode(_pad_b64(encrypted_b64))
    except Exception:
        return ""
    hash_bytes = hashlib.sha256(key.encode("utf-8")).digest()
    out = bytearray()
    for i, b in enumerate(data):
        out.append(b ^ hash_bytes[i % len(hash_bytes)])
    try:
        return out.decode("utf-8")
    except Exception:
        return out.decode("latin-1", errors="ignore")

def clean_m3u8_text(playlist: str) -> str:
    """Remove lines that start with any prefix in `remove_prefixes`.
    Preserves other lines and their original newline characters.
    """
    # List of prefixes to remove
    # Comparison is case-insensitive.
    remove_prefixes = ["#EXT-X-MOUFLON"]

    # Keep original line endings using splitlines(keepends=True)
    lines = playlist.splitlines(keepends=True)
    cleaned_lines = []
    for ln in lines:
        stripped = ln.lstrip()
        if any(stripped.lower().startswith(p.lower()) for p in remove_prefixes):
            continue
        cleaned_lines.append(ln)
    return "".join(cleaned_lines)

def _decode_m3u8_mouflon_files(m3u8_text: str) -> str:
    """Find '#EXT-X-MOUFLON:URI:<url>' (v2) lines and decode by reversing and decrypting the segment."""
    if "#EXT-X-MOUFLON" not in m3u8_text:
        return m3u8_text
    lines = m3u8_text.splitlines()
    pdkey = _get_pdkey()
    if pdkey is None:
        logger.error("Skipping decryption due to missing pdkey. Encrypted streams will not play.")
        return m3u8_text  # Return original without decoding
    
    invalid_decryptions = 0
    for idx, line in enumerate(lines):
        # Handle v2: #EXT-X-MOUFLON:URI:<full_url_with_encrypted_segment>
        if line.startswith("#EXT-X-MOUFLON:URI:"):
            uri = line.split(":", 2)[-1].strip()
            # Extract encrypted segment from URI pattern: .../{segnum}_{encrypted}_{timestamp}_...
            match = re.search(r'_(\d+)_([^_]+)_(\d+)', uri)
            if match:
                encrypted_segment = match.group(2)
                # Reverse the segment, then apply decryption
                reversed_segment = encrypted_segment[::-1]
                dec = _mouflon_decrypt_b64(reversed_segment, pdkey)
                if dec:
                    # Replace encrypted segment in URI with decrypted value
                    new_uri = uri.replace(f'_{encrypted_segment}_', f'_{dec}_')
                    lines[idx] = f"#EXT-X-MOUFLON:URI:{new_uri}"
                    # Find next non-empty line and replace 'media.mp4' if present
                    for j in range(idx + 1, min(len(lines), idx + 6)):
                        candidate = lines[j]
                        if candidate.strip() == "":
                            continue
                        if "media.mp4" in candidate:
                            lines[j] = new_uri
                            break
                else:
                    invalid_decryptions += 1
    
    if invalid_decryptions > 0:
        logger.error(f"Decryption failed for {invalid_decryptions} segments. Check pdkey in keys.txt.")
        # If all decryptions fail, return original to avoid broken stream
        mouflon_count = len([l for l in lines if l.startswith("#EXT-X-MOUFLON:")])
        if mouflon_count > 0 and invalid_decryptions == mouflon_count:
            logger.error("All decryptions invalid. Returning original m3u8.")
            return m3u8_text
    
    return "\n".join(lines)

def _extract_psch_and_pkey(m3u8_text):
    """Return (psch_version, pkey) from #EXT-X-MOUFLON:PSCH line, preferring the one matching loaded pkey."""
    psch_lines = []
    for line in m3u8_text.splitlines():
        l = line.strip()
        if not l:
            continue
        if l.upper().startswith('#EXT-X-MOUFLON:PSCH'):
            psch_lines.append(l)

    if not psch_lines:
        return '', ''

    # Get loaded pkey to match against
    loaded_pkey = _get_pkey()
    
    # Collect all v2 PSCH lines
    v2_lines = []
    for l in psch_lines:
        parts_tmp = l.split(':', 3)
        if len(parts_tmp) > 2 and parts_tmp[2].lower().startswith('v2'):
            v2_lines.append(l)

    # If we have a loaded pkey, try to find matching v2 line
    if loaded_pkey and v2_lines:
        for l in v2_lines:
            parts = l.split(':', 3)
            if len(parts) > 3 and parts[3] == loaded_pkey:
                version = parts[2].lower() if len(parts) > 2 else ''
                pkey = parts[3]
                logger.debug(f"Selected v2 PSCH line matching loaded pkey: {pkey}")
                return version, pkey
        logger.warning(f"Loaded pkey '{loaded_pkey}' not found in playlist. Using last v2 line.")
    
    # Fallback: use last v2 line if available, otherwise last PSCH line
    if v2_lines:
        selected_line = v2_lines[-1]
    else:
        selected_line = psch_lines[-1]
    parts = selected_line.split(':', 3)
    version = parts[2].lower() if len(parts) > 2 else ''
    pkey = parts[3] if len(parts) > 3 else ''
    return version, pkey

def _make_absolute(base, ref):
    return urllib.parse.urljoin(base, ref)

def _shared_segment(key, download):
    """Return (bytes, headers) for a segment, downloading it only once when two requests come in.

    Returns None if the download failed, then the caller fetches it the normal way.
    """
    with _segment_lock:
        if key in _segment_cache:
            return _segment_cache[key]
        event = _segment_pending.get(key)
        owner = event is None
        if owner:
            event = _segment_pending[key] = threading.Event()
    if not owner:
        # Same segment is already on its way, wait for it
        event.wait(REQUEST_TIMEOUT * 2)
        with _segment_lock:
            return _segment_cache.get(key)
    result = None
    try:
        result = download()
    finally:
        with _segment_lock:
            if result is not None:
                _segment_cache[key] = result
                while len(_segment_cache) > SEGMENT_CACHE_SIZE:
                    _segment_cache.pop(next(iter(_segment_cache)))
            _segment_pending.pop(key, None)
            event.set()
    return result

def _fetch_with_retries(url, headers=None, timeout=REQUEST_TIMEOUT, retries=MAX_FETCH_RETRIES, method='GET'):
    """Fetch URL with retries using requests.Session. Returns response or raises exception."""
    last_exc = None
    hdrs = headers or FORWARD_HEADERS
    for attempt in range(1, retries + 1):
        try:
            resp = _global_session.request(method, url, headers=hdrs, timeout=timeout)
            # For non-2xx, raise HTTPError to match original behavior
            resp.raise_for_status()
            return resp
        except requests.exceptions.HTTPError as he:
            # Return the response for caller to inspect status
            return resp # type: ignore
        except requests.exceptions.RequestException as e:
            last_exc = e
            time.sleep(0.2 * attempt)
    if last_exc:
        raise last_exc
    raise requests.exceptions.RequestException("Failed to fetch after multiple attempts")

def _normalize_strip_psch_pkey(url: str) -> str:
    """Return URL with psch/pkey removed from the query for cache lookups."""
    try:
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        q.pop('psch', None)
        q.pop('pkey', None)
        new_q = urllib.parse.urlencode({k: v[0] for k, v in q.items()}) if q else ''
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_q, parsed.fragment))
    except Exception:
        return url

def _add_audio_renditions(lines):
    """Announce the muxed audio as its own rendition in a master playlist (same variant URL).

    inputstream.adaptive only takes the video track from muxed fMP4 segments, so without this there is no sound.
    The audio URL gets an extra parameter, with the identical URL ISA mixes up both playlists and the video stalls.
    """
    if not any(l.startswith('#EXT-X-STREAM-INF') for l in lines):
        return lines
    media, result = [], []
    for idx, line in enumerate(lines):
        if line.startswith('#EXT-X-STREAM-INF') and idx + 1 < len(lines):
            group = f"aud{len(media)}"
            media.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{group}",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="{lines[idx + 1].strip()}&track=audio"')
            line = f'{line},AUDIO="{group}"'
        result.append(line)
    # The renditions go after the header lines, before the first variant
    first = next(i for i, l in enumerate(result) if l.startswith('#EXT-X-STREAM-INF'))
    return result[:first] + media + result[first:]

def _variant_model(url):
    """Return (model id, suffix like '_480p' or '') for a variant playlist URL, or (None, None)."""
    m = re.search(r'/(\d+)/\1(_[^/.]+)?\.m3u8$', urllib.parse.urlparse(url).path)
    return (m.group(1), m.group(2) or '') if m else (None, None)

def _cam_status(model_id):
    """Return (status, is_live, stream name) from the cam API, cached for STATUS_TTL. None if the API fails."""
    now = time.time()
    cached = _status_cache.get(model_id)
    if cached and now - cached[0] < STATUS_TTL:
        return cached[1:]
    try:
        resp = _global_session.get(API_ENDPOINT_MODEL_WITH_ID.format(model_id), timeout=REQUEST_TIMEOUT, headers={
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": FORWARD_HEADERS["User-Agent"],
        })
        data = resp.json()
        user = data["user"]["user"]
        result = (user.get("status") or "unknown", bool(user.get("isLive")),
                  (data.get("cam") or {}).get("streamName") or model_id)
    except Exception as e:
        logger.warning(f"Status check for model {model_id} failed: {e}")
        return None
    _status_cache[model_id] = (now,) + result
    return result

def _playlist_numbers(text):
    """Return (media sequence, number of segments, discontinuity sequence) of a media playlist."""
    seq = re.search(r'^#EXT-X-MEDIA-SEQUENCE:(\d+)', text, flags=re.MULTILINE)
    disc = re.search(r'^#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)', text, flags=re.MULTILINE)
    count = len(re.findall(r'^#EXTINF', text, flags=re.MULTILINE))
    return (int(seq.group(1)) if seq else 0, count, int(disc.group(1)) if disc else 0)

def _check_stream_gone(key, url):
    """A variant playlist answered with an error. Return ('moved', new URL), ('ended', status) or None.

    None means it looks like a short hiccup, the error goes to the player as before.
    """
    model_id, suffix = _variant_model(url)
    if not model_id:
        return None
    # A short hiccup was just checked: do not probe all CDN domains again on every poll
    if time.time() - _gone_quiet.get(key, 0) < STATUS_TTL:
        return None
    info = _cam_status(model_id)
    if info is None:
        return None
    status, is_live, stream_name = info
    if status != 'public' or not is_live:
        return ('ended', status if is_live else 'offline')

    # Still public: the stream was restarted, probably on another server. Find the same quality again.
    _gone_quiet[key] = time.time()
    master_url = _pick_cdn(stream_name)
    if not master_url:
        return None
    try:
        resp = _fetch_with_retries(master_url)
        if resp.status_code != 200:
            return None
        text = resp.text
    except Exception:
        return None
    new_url = None
    if '#EXT-X-STREAM-INF' not in text:
        new_url = master_url  # --best: the "master" is the media playlist itself
    else:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                cand = _make_absolute(master_url, line)
                if _variant_model(cand) == (model_id, suffix):
                    new_url = cand
                    break
    if not new_url:
        return None
    # Keep psch/pkey of the old URL, the CDN needs them
    old_q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    pr = urllib.parse.urlsplit(new_url)
    q = urllib.parse.parse_qs(pr.query)
    for k in ('psch', 'pkey'):
        if k in old_q and k not in q:
            q[k] = old_q[k]
    new_url = urllib.parse.urlunsplit((pr.scheme, pr.netloc, pr.path, urllib.parse.urlencode({k: v[0] for k, v in q.items()}), ''))
    if _normalize_strip_psch_pkey(new_url) == _normalize_strip_psch_pkey(url):
        return None  # same playlist, nothing moved
    _gone_quiet.pop(key, None)
    with _move_lock:
        seq, count, disc = _variant_state.get(key, (0, 0, 0))
        _variant_moves[key] = {'url': new_url, 'old_end': seq + count, 'old_disc': disc, 'first': None, 'offset': 0}
    logger.info(f"Stream of model {model_id} restarted, following the new playlist")
    return ('moved', new_url)

def _continue_numbering(text, move):
    """Shift sequence numbers of a followed playlist so they go on after the old one, mark the break."""
    seq, _, disc = _playlist_numbers(text)
    if move['first'] is None:
        move['first'] = seq
        move['offset'] = max(0, move['old_end'] - seq)
        move['first_disc'] = disc
    lines, out, idx, tagged = text.splitlines(), [], 0, False
    for line in lines:
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:') or line.startswith('#EXT-X-DISCONTINUITY-SEQUENCE:'):
            continue
        if line.startswith('#EXTINF'):
            if seq + idx == move['first']:
                out.append('#EXT-X-DISCONTINUITY')
                tagged = True
            idx += 1
        out.append(line)
    # The discontinuity sequence goes up by one once the marked segment has left the window.
    # Only count the new playlist's own breaks since we started following it, a moved stream keeps its old count.
    header = [f'#EXT-X-MEDIA-SEQUENCE:{seq + move["offset"]}',
              f'#EXT-X-DISCONTINUITY-SEQUENCE:{move["old_disc"] + disc - move["first_disc"] + (0 if tagged else 1)}']
    first_tag = next((i for i, l in enumerate(out) if l.startswith('#EXT-X-TARGETDURATION')), 1)
    return '\n'.join(out[:first_tag + 1] + header + out[first_tag + 1:]) + '\n'

def _ended_playlist(key, status):
    """Empty media playlist with ENDLIST, so players stop cleanly instead of waiting."""
    seq, count, disc = _variant_state.get(key, (0, 0, 0))
    return ("#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:2\n"
            f"#EXT-X-MEDIA-SEQUENCE:{seq + count}\n#EXT-X-DISCONTINUITY-SEQUENCE:{disc}\n"
            f"# Stream ended (status: {status})\n#EXT-X-ENDLIST\n")

class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Suppress default logging by doing nothing
        pass

    def handle(self):
        """Override to catch Windows socket errors (10053/10054) during request handling."""
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError) as e:
            # Handle Windows-specific socket errors for client disconnections
            if hasattr(e, 'winerror') and e.winerror in (10054, 10053):
                logger.debug(f"Client disconnected during request handling: {e}")
            else:
                logger.error(f"Unhandled socket error during request handling: {e}")
        except Exception as e:
            logger.error(f"Unexpected error in request handler: {e}")

    def _send_health(self, with_body=True):
        """Small status answer for monitoring (Docker healthcheck, Uptime Kuma etc.)."""
        body = json.dumps({"status": "ok", "uptime_seconds": int(time.time() - START_TIME)}).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        if with_body:
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def do_HEAD(self):
        """Handle HEAD requests so clients can probe resources (avoid 501)."""
        path = self.path
        if path.rstrip('/') == '/proxy/health':
            self._send_health(with_body=False)
            return
        qs = urllib.parse.urlparse(path).query
        params = urllib.parse.parse_qs(qs)
        
        if 'url' in params:
            orig = urllib.parse.unquote(params['url'][0])
        elif path == '/' and _stream_m3u8_url:
            orig = _stream_m3u8_url
        elif path.startswith('/') and len(path) > 1:
            username = path[1:]  # Extract username from /username
            orig = fetch_stream_url(username)
            if not orig:
                self.send_response(404)
                self.send_header('Connection', 'close')
                self.end_headers()
                return
        else:
            self.send_response(400)
            self.send_header('Connection', 'close')
            self.end_headers()
            return
        
        # normalized cache hit check (no body needed)
        norm = _normalize_strip_psch_pkey(orig)
        cached = _init_cache.get(orig) or _init_cache.get(norm)
        if cached:
            try:
                self.send_response(200)
                for h, v in cached.get('headers', {}).items():
                    self.send_header(h, v)
                self.send_header('Content-Length', str(len(cached['bytes'])))
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
            except Exception as e:
                logger.error("Error serving cached HEAD for %s: %s" % (orig, e))
            return

        # build upstream headers to forward
        upstream_headers = dict(FORWARD_HEADERS)
        for hdr in ('Range', 'User-Agent', 'Accept', 'Accept-Encoding', 'Referer', 'Origin', 'If-None-Match', 'If-Modified-Since', 'Cookie'):
            v = self.headers.get(hdr)
            if v:
                upstream_headers[hdr] = v

        # try HEAD first, fall back to GET but do not read body
        try:
            resp = _fetch_with_retries(orig, headers=upstream_headers, method='HEAD')
        except Exception as e:
            try:
                self.send_response(502)
                self.send_header('Connection', 'close')
                self.end_headers()
            except Exception:
                pass
            logger.error("HEAD probe failed for %s: %s" % (orig, e))
            return

        # Handle response
        try:
            status = resp.status_code
        except Exception:
            status = 200
        try:
            self.send_response(status)
            for h in ('Content-Type','Content-Length','Content-Range','Accept-Ranges','Transfer-Encoding','Content-Encoding','Cache-Control','ETag','Set-Cookie'):
                v = resp.headers.get(h)
                if v:
                    self.send_header(h, v)
            self.send_header('Connection', 'close')
            self.end_headers()
        except Exception as e:
            logger.error("Error forwarding HEAD response for %s: %s" % (orig, e))
        return

    def do_GET(self):
        path = self.path
        if path.rstrip('/') == '/proxy/health':
            self._send_health()
            return
        qs = urllib.parse.urlparse(path).query
        params = urllib.parse.parse_qs(qs)
        
        if 'url' in params:
            orig = urllib.parse.unquote(params['url'][0])
        elif path == '/' and _stream_m3u8_url:
            orig = _stream_m3u8_url
        elif path.startswith('/') and len(path) > 1:
            username = path[1:]  # Extract username from /username
            logger.info(f"New connection request for username: {username}")
            orig = fetch_stream_url(username)
            if not orig:
                self.send_response(404)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Connection', 'close')
                self.end_headers()
                try:
                    self.wfile.write(b'Stream not found or offline')
                except Exception:
                    pass
                return
            # Log the proxy URL for the master playlist
            host, port = self.server.server_address # type: ignore
            proxy_url = f"http://{host}:{port}/?url={urllib.parse.quote(orig)}"
            logger.info(f"Proxy URL for {username}: {proxy_url}")            
        else:
            self.send_response(400)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Connection', 'close')
            self.end_headers()
            try:
                self.wfile.write(b'No url parameter or invalid path')
            except Exception:
                pass
            return

        # Early halt if key fault detected and this is a segment request
        global _key_fault_detected
        is_playlist = orig.endswith('.m3u8')
        if _key_fault_detected and not is_playlist:
            logger.error("Key fault detected, halting segment request: %s" % orig)
            self.send_response(403)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Connection', 'close')
            self.end_headers()
            try:
                self.wfile.write(b'Decode key error: Playback halted due to invalid key. Check keys.txt.')
            except Exception:
                pass
            return

        # Reset flag on playlist request (allow recovery)
        if is_playlist:
            _key_fault_detected = False

        # normalized incoming URL and check init cache (exact or normalized key)
        norm = _normalize_strip_psch_pkey(orig)
        cached = _init_cache.get(orig) or _init_cache.get(norm)
        if cached:
            try:
                self.send_response(200)
                for h, v in cached.get('headers', {}).items():
                    self.send_header(h, v)
                self.send_header('Content-Length', str(len(cached['bytes'])))
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                self.wfile.write(cached['bytes'])
            except Exception as e:
                pass
            return

        logger.debug("Incoming request for: %s -> orig: %s" % (self.path, orig))

        # Build upstream headers and forward important client headers
        upstream_headers = dict(FORWARD_HEADERS)
        for hdr in ('Range', 'User-Agent', 'Accept', 'Accept-Encoding', 'Referer', 'Origin', 'If-None-Match', 'If-Modified-Since', 'Cookie'):
            v = self.headers.get(hdr)
            if v:
                upstream_headers[hdr] = v

        # Playlists often carry a query (.m3u8?playlistType=...), so check the path
        is_segment = not urllib.parse.urlparse(orig).path.endswith('.m3u8')
        # FFmpeg asks with "Range: bytes=0-", that is the whole file as well
        if _split_audio and _segment_cache_on and is_segment and upstream_headers.get('Range', 'bytes=0-') == 'bytes=0-':
            def download():
                logger.debug("Fetching segment from CDN: %s" % orig)
                hdrs = {k: v for k, v in upstream_headers.items() if k != 'Range'}
                r = _fetch_with_retries(orig, headers=hdrs, method='GET')
                if r.status_code != 200:
                    return None
                # Same headers as the direct way, so the player sees no difference
                keep = {h: r.headers[h] for h in ('Content-Type', 'Accept-Ranges', 'ETag', 'Last-Modified', 'Cache-Control') if r.headers.get(h)}
                keep.setdefault('Content-Type', 'video/mp4')
                return r.content, keep
            started = time.time()
            try:
                shared = _shared_segment(norm, download)
            except Exception as e:
                logger.debug("Shared segment fetch failed for %s: %s" % (orig, e))
                shared = None
            if shared:
                data, keep = shared
                logger.debug("Segment answered after %d ms (%d bytes): %s" % ((time.time() - started) * 1000, len(data), orig))
                try:
                    self.send_response(200)
                    for h, v in keep.items():
                        self.send_header(h, v)
                    self.send_header('Content-Length', str(len(data)))
                    self.send_header('Connection', 'keep-alive')
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError) as e:
                    logger.debug("Client disconnected during segment response for %s: %s" % (orig, e))
                return

        if is_segment:
            logger.debug("Fetching segment from CDN (uncached): %s" % orig)
        # Variant playlist whose stream was restarted elsewhere: fetch the new one
        req_key = norm
        move = _variant_moves.get(req_key) if _stream_check and not is_segment else None
        if move:
            orig = move['url']
        try:
            resp = _fetch_with_retries(orig, headers=upstream_headers, method='GET')
        except Exception as e:
            self.send_response(502)
            self.send_header('Connection', 'close')
            self.end_headers()
            try:
                self.wfile.write(("Proxy fetch failure: %s" % str(e)).encode('utf-8'))
            except Exception:
                pass
            logger.error("Proxy fetch final failure for %s: %s" % (orig, e))
            return

        # Check for 418 error (indicates invalid segment URL, likely due to wrong key)
        if resp.status_code == 418:
            logger.error(f"Upstream returned 418 (invalid segment URL) for {orig}. Pdkey may be wrong or outdated.")
            _key_fault_detected = True  # Set flag to halt further segment requests
            # For playlists, return custom m3u8 to minimize error dialog
            if is_playlist:
                custom_playlist = "#EXTM3U\n#EXT-X-VERSION:3\n# Decode key error: Check keys.txt for the correct pkey:pdkey.\n"
                body = custom_playlist.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                self.wfile.write(body)
                return
            # For segments, return 403
            self.send_response(403)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Connection', 'close')
            self.end_headers()
            try:
                self.wfile.write(b'Decode key error: Invalid segment URL. Check keys.txt for the correct pkey:pdkey.')
            except Exception:
                pass
            return

        # Variant playlist gone: restarted stream (follow it) or ended (tell the player)
        if resp.status_code >= 400 and _stream_check and not is_segment and '/master/' not in orig:
            gone = _check_stream_gone(req_key, orig)
            if gone and gone[0] == 'moved':
                orig = gone[1]
                move = _variant_moves.get(req_key)
                try:
                    resp = _fetch_with_retries(orig, headers=upstream_headers, method='GET')
                except Exception as e:
                    logger.error("Fetching the new playlist failed for %s: %s" % (orig, e))
            elif gone and gone[0] == 'ended':
                logger.info(f"Stream ended (status: {gone[1]}), telling the player")
                body = _ended_playlist(req_key, gone[1]).encode('utf-8')
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Connection', 'keep-alive')
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

        # Pass through other HTTPError statuses (using status_code instead of isinstance)
        if resp.status_code >= 400:
            self.send_response(resp.status_code)
            self.send_header('Connection', 'close')
            self.end_headers()
            return

        try:
            content_type = resp.headers.get('Content-Type', '')
        except Exception:
            content_type = ''

        is_playlist = orig.endswith('.m3u8') or content_type in (
            'application/vnd.apple.mpegurl', 'application/x-mpegURL', 'text/plain'
        )

        # Playlist path (rewrite LL-HLS attribute URIs and plain URLs, inject psch/pkey)
        if is_playlist:
            try:
                text = resp.text  # requests handles decompression
                text = _decode_m3u8_mouflon_files(text)
                psch, pkey = _extract_psch_and_pkey(text)
                if _stream_check and '#EXTINF' in text:
                    if move:
                        text = _continue_numbering(text, move)
                    _variant_state[req_key] = _playlist_numbers(text)

                def _inject_and_proxy(abs_url: str) -> str:
                    # Always use v2 (reverse + decrypt algorithm)
                    pr = urllib.parse.urlsplit(abs_url)
                    q = urllib.parse.parse_qs(pr.query, keep_blank_values=True)
                    q['psch'] = ['v2']
                    if pkey and 'pkey' not in q:
                        q['pkey'] = [pkey]
                    new_q = urllib.parse.urlencode({k: v[0] for k, v in q.items()})
                    abs2 = urllib.parse.urlunsplit((pr.scheme, pr.netloc, pr.path, new_q, pr.fragment))
                    # Relative, so it also works behind a reverse proxy (other host, https, sub path).
                    # The upstream file name goes in the path. Without it FFmpegDirect on Kodi 22 (FFmpeg 9)
                    # did not open the stream. Only the url parameter is read, the name is ignored.
                    name = urllib.parse.quote(pr.path.rsplit('/', 1)[-1] or 'x')
                    return name + '?url=' + urllib.parse.quote(abs2, safe='')

                def _rewrite_uri_attr(line: str) -> str:
                    m = re.search(r'URI=(?:"([^"]+)"|([^,]+))', line, flags=re.IGNORECASE)
                    if not m:
                        return line
                    uri = (m.group(1) or m.group(2) or '').strip()
                    if not uri:
                        return line
                    absu = _make_absolute(orig, uri)
                    prox = _inject_and_proxy(absu)
                    return re.sub(r'URI=(?:"[^"]+"|[^,]+)', f'URI="{prox}"', line, flags=re.IGNORECASE)

                out = []
                for line in text.splitlines():
                    s = line.strip()
                    u = s.upper()
                    # Rewrite all attribute-URI tags including audio renditions
                    if (u.startswith('#EXT-X-MEDIA') or
                        u.startswith('#EXT-X-I-FRAME-STREAM-INF') or
                        u.startswith('#EXT-X-MAP') or
                        u.startswith('#EXT-X-KEY') or
                        u.startswith('#EXT-X-PART') or
                        u.startswith('#EXT-X-PRELOAD-HINT') or
                        u.startswith('#EXT-X-RENDITION-REPORT')):
                        out.append(_rewrite_uri_attr(line))
                        continue

                    # Rewrite plain URL lines (variants or segments)
                    if s and not s.startswith('#'):
                        absu = _make_absolute(orig, s)
                        out.append(_inject_and_proxy(absu))
                        continue

                    out.append(line)

                if _split_audio:
                    out = _add_audio_renditions(out)

                # Join rewritten playlist and run cleanup after decryption/rewrites
                out_text = "\n".join(out) + "\n"
                out_text = clean_m3u8_text(out_text)
                # Debug: print final playlist to console and log it at debug level
                try:
                    logger.debug("Final playlist being returned to player:\n%s", out_text)
                except Exception:
                    pass

                body = out_text.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError) as e:
                    logger.debug("Client disconnected during playlist response for %s: %s" % (orig, e))
                except OSError as e:
                    if hasattr(e, 'winerror') and e.winerror == 10053:
                        logger.debug("Client disconnected during playlist response for %s: %s" % (orig, e))
                    else:
                        raise
                return
            except Exception as e:
                self.send_response(502)
                self.send_header('Connection', 'close')
                self.end_headers()
                logger.error("Error processing playlist response for %s: %s" % (orig, e))
                return

        # Binary/segment path (supports ranges)
        upstream_status = resp.status_code
        try:
            self.send_response(upstream_status)
        except Exception:
            self.send_response(200)
        for h in ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges', 'ETag', 'Last-Modified', 'Cache-Control'):
            v = resp.headers.get(h)
            if v:
                self.send_header(h, v)
        te = resp.headers.get('Transfer-Encoding')
        if te:
            self.send_header('Transfer-Encoding', te)
        ce = resp.headers.get('Content-Encoding')
        if ce:
            self.send_header('Content-Encoding', ce)
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        # Streaming logic
        first = True
        try:
            for chunk in resp.iter_content(CHUNK_SIZE):
                if not chunk:
                    continue
                if first:
                    if b'ftyp' in chunk or b'moov' in chunk or b'sidx' in chunk:
                        logger.debug("Atoms seen in first chunk from %s" % orig)
                    first = False
                self.wfile.write(chunk)
            return
        except (BrokenPipeError, ConnectionResetError) as e:
            # Client disconnected (common with Kodi/VLC); log at debug to reduce noise
            logger.debug("Client disconnected during streaming for %s: %s" % (orig, e))
            return
        except OSError as e:
            # Handle Windows-specific socket errors (10054: remote close, 10053: local abort)
            if hasattr(e, 'winerror') and e.winerror in (10054, 10053):
                logger.debug("Client disconnected during streaming for %s: %s" % (orig, e))
                return
            else:
                # Re-raise other OSError (e.g., network issues)
                raise
        except Exception as e:
            try:
                self.send_response(502)
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(("Proxy processing error: %s" % str(e)).encode('utf-8'))
            except Exception:
                pass
            logger.error("Error processing response for %s: %s" % (orig, e))
            return

class HLSProxy:
    def __init__(self, host='127.0.0.1', port=0):
        self.host = host
        self.port = int(port) if port is not None else 0
        self._server = None
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        with self._lock:
            if self._server:
                return (self.host, self._server.server_address[1])
            server = ThreadingHTTPServer((self.host, self.port), _ProxyHandler)
            self._server = server
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self._thread = t
            logger.info("HLS proxy started on %s:%d" % (self.host, server.server_address[1]))
            return (self.host, server.server_address[1])

    def stop(self):
        with self._lock:
            if not self._server:
                return
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
            self._thread = None
            logger.info("HLS proxy stopped")

    def get_local_url(self, original_url):
        host, port = self.start()
        return f'http://{host}:{port}/?url=' + urllib.parse.quote(original_url, safe='')

# singleton
_proxy_instance = None

def get_proxy(port=None):
    global _proxy_instance
    if _proxy_instance is None:
        _proxy_instance = HLSProxy(host='127.0.0.1', port=(int(port) if port else 0))
        _proxy_instance.start()
        return _proxy_instance

    if port and int(port) != _proxy_instance.port:
        try:
            _proxy_instance.stop()
        except Exception:
            pass
        logger.info("Restarting HLS proxy on new port %s" % port)
        _proxy_instance = HLSProxy(host='127.0.0.1', port=int(port))
        _proxy_instance.start()
    return _proxy_instance

def _resolve_user_id(username):
    """Resolve a username to its model id. Returns None on failure."""
    headers = {
        "Referer": f"https://www.stripchat.com/{username}",
        "User-Agent": FORWARD_HEADERS["User-Agent"]
    }
    try:
        resp = _global_session.get(API_ENDPOINT_USERID.format(username), headers=headers, timeout=REQUEST_TIMEOUT)
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            logger.error(f"Unexpected user id response for {username} (HTTP {resp.status_code})")
            return None
        user_id = data.get("id")
        if not user_id:
            # The API reports a missing/deleted profile as title + description
            logger.error(f"No model id for {username}: {data.get('description', 'unknown reason')}")
            return None
        return str(user_id)
    except Exception as e:
        logger.error(f"Failed to resolve model id for {username}: {e}")
        return None

def _pick_cdn(stream_name):
    """Return the master M3U8 URL on the chosen CDN, in auto mode on the first domain that answers."""
    global _cdn_working
    suffix = "" if _use_best else "_auto"
    if _cdn_choice != 'auto':
        return M3U8_URL.format(CDN_DOMAINS[_cdn_choice], stream_name, stream_name, suffix)

    # Last working domain first, then the rest in list order
    domains = list(CDN_DOMAINS.values())
    if _cdn_working in domains:
        domains.remove(_cdn_working)
        domains.insert(0, _cdn_working)
    for domain in domains:
        url = M3U8_URL.format(domain, stream_name, stream_name, suffix)
        try:
            resp = _global_session.get(url, headers=FORWARD_HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                if domain != _cdn_working:
                    logger.info(f"Using CDN {domain}")
                    _cdn_working = domain
                return url
            logger.warning(f"CDN {domain} answered with HTTP {resp.status_code}, trying next")
        except requests.exceptions.RequestException as e:
            logger.warning(f"CDN {domain} not reachable ({type(e).__name__}), trying next")
    logger.error("No CDN domain delivered the playlist")
    return None

def fetch_stream_url(username):
    """Fetch the M3U8 URL for the given username."""
    # Strip .m3u8 from username if present
    if username.endswith('.m3u8'):
        username = username[:-5]  # Strip .m3u8 from username
    # Check cache first
    now = time.time()
    if username in _username_m3u8_cache:
        cached_time, cached_url = _username_m3u8_cache[username]
        if now - cached_time < CACHE_TTL_SECONDS:
            return cached_url
        else:
            del _username_m3u8_cache[username]  # Expired, remove
    
    # The username based cam endpoint is gone, resolve the model id first
    user_id = _resolve_user_id(username)
    if not user_id:
        return None

    api_url = API_ENDPOINT_MODEL_WITH_ID.format(user_id)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"https://www.stripchat.com/{username}",
        "User-Agent": FORWARD_HEADERS["User-Agent"]
    }
    try:
        resp = _global_session.get(api_url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        if not data or not data.get("cam") or not data.get("user"):
            logger.error("Invalid API response or stream offline")
            return None
        user_data = data["user"]["user"]
        if not user_data["isLive"] or user_data["status"] != "public":
            logger.error(f"Stream offline or private (status: {user_data['status']})")
            return None
        # The API no longer sends streamName (Dec 2026); the static playlist URL uses the model id
        stream_name = data["cam"].get("streamName") or user_id
        m3u8_url = _pick_cdn(stream_name)
        if not m3u8_url:
            return None
        # Cache the result
        _username_m3u8_cache[username] = (now, m3u8_url)
        return m3u8_url
    except Exception as e:
        logger.error(f"Failed to fetch stream URL for {username}: {e}")
        return None

def main():
    parser = argparse.ArgumentParser(description="Standalone HLS Proxy for Stripchat")
    parser.add_argument('username', nargs='?', help='Username of the streamer (optional; if not provided, proxy waits for /username requests)')
    parser.add_argument('--port', type=int, default=0, help='Port to run the proxy on (default: auto)')
    parser.add_argument('--host', type=str, default='127.0.0.1', help='Host to bind to (default: 127.0.0.1)')
    parser.add_argument('--proxy', type=str, help='Proxy URL (e.g., socks4://ip:port or http://ip:port). Optional.')
    parser.add_argument('--source-ip', type=str, help='Local IP address for all outgoing requests (choose the network interface). Optional.')
    parser.add_argument('--best', action='store_true', help='Use best quality only playlist instead of variants playlist')
    parser.add_argument('--cdn', choices=['auto'] + list(CDN_DOMAINS), default='auto', help='CDN domain for the playlists (default: auto, first one that works)')
    parser.add_argument('--split-audio', action='store_true', help='List the audio as its own rendition in the master playlist (needed for sound with Kodi inputstream.adaptive)')
    parser.add_argument('--no-segment-cache', action='store_true', help='With --split-audio: fetch every segment request from the CDN (no shared cache)')
    parser.add_argument('--no-stream-check', action='store_true', help='Do not check the stream status when a playlist disappears (default: follow a restarted stream, otherwise tell the player it ended)')
    parser.add_argument('--verbose', action='store_true', help='Enable verbose logging (includes debug messages from ProxyHandler)')
    args = parser.parse_args()

    # Adjust logging level based on verbose flag
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    else:
        logging.getLogger().setLevel(logging.INFO)

    # Set global flag for best quality
    global _use_best
    _use_best = args.best

    global _cdn_choice
    _cdn_choice = args.cdn

    global _split_audio
    _split_audio = args.split_audio

    global _segment_cache_on
    _segment_cache_on = not args.no_segment_cache

    global _stream_check
    _stream_check = not args.no_stream_check

    # Send all requests from this local address (several network interfaces)
    if args.source_ip:
        try:
            # Fails right away if the address does not belong to this machine
            with socket.socket(socket.AF_INET6 if ':' in args.source_ip else socket.AF_INET) as probe:
                probe.bind((args.source_ip, 0))
        except OSError as e:
            logger.error(f"--source-ip {args.source_ip} cannot be used on this machine: {e}")
            sys.exit(1)
        source_adapter = _SourceIPAdapter(args.source_ip, pool_connections=30, pool_maxsize=30)
        _global_session.mount('https://', source_adapter)
        _global_session.mount('http://', source_adapter)
        logger.info(f"Outgoing requests from {args.source_ip}")

    # Configure proxy if provided
    if args.proxy:
        proxies = {
            'http': args.proxy,
            'https': args.proxy
        }
        _global_session.proxies.update(proxies)
        logger.info(f"Using proxy: {args.proxy}")

    global _stream_m3u8_url
    if args.username:
        # Fetch the M3U8 URL for the username and set as default
        m3u8_url = fetch_stream_url(args.username)
        if not m3u8_url:
            logger.error("Could not fetch stream URL. Exiting.")
            return
        _stream_m3u8_url = m3u8_url
        logger.info(f"Default stream set for username: {args.username}")

    # Load pkey and pdkey once at startup from keys.txt (format: pkey:pdkey)
    global _pkey, _pdkey
    if getattr(sys, 'frozen', False):
        # Running as bundled executable
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        # Running as script
        exe_dir = os.path.dirname(os.path.abspath(__file__))
    keys_file = os.path.join(exe_dir, 'keys.txt')
    try:
        with open(keys_file, 'r') as f:
            keys_content = f.read().strip()
        if not keys_content:
            logger.error("keys.txt is empty. Playback will fail for encrypted streams.")
            _pkey = None
            _pdkey = None
        elif ':' not in keys_content:
            logger.error("Invalid format in keys.txt. Expected format: pkey:pdkey")
            _pkey = None
            _pdkey = None
        else:
            parts = keys_content.split(':', 1)
            _pkey = parts[0].strip()
            _pdkey = parts[1].strip()
            if not _pkey or not _pdkey:
                logger.error("Empty pkey or pdkey in keys.txt. Playback will fail for encrypted streams.")
                _pkey = None
                _pdkey = None
            else:
                logger.info(f"Loaded pkey: {_pkey}")
                logger.debug(f"Loaded pdkey from keys.txt")
    except FileNotFoundError:
        logger.error("keys.txt not found in the script directory. Please create it with format: pkey:pdkey")
        _pkey = None
        _pdkey = None
    except Exception as e:
        logger.error(f"Failed to read keys from keys.txt: {e}")
        _pkey = None
        _pdkey = None

    # Start the proxy
    proxy = HLSProxy(host=args.host, port=args.port)
    host, port = proxy.start()

    # Log the URL to use
    if _stream_m3u8_url:
        proxy_url = f"http://{host}:{port}/?url={urllib.parse.quote(_stream_m3u8_url)}"
        logger.info(f"Default stream proxy URL: {proxy_url}")
        logger.info(f"Shortform default URL: http://{host}:{port}/")
    logger.info(f"Proxy listening on http://{host}:{port}/ (supports /username for dynamic streams)")
    logger.info("Proxy is running. Press Ctrl+C to stop.")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Stopping proxy...")
        proxy.stop()

if __name__ == "__main__":
    main()