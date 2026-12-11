# Stripchat Standalone Proxy

This project provides a standalone proxy server for streaming from the Stripchat platform. The proxy allows users to fetch streams by specifying a username from the command line or dynamically via HTTP requests. It automatically selects an available port if none is specified and logs the URL to be used for streaming. It also handles the decoding of the newly added scrambling of playlist file urls by Stripchat.

## Changes

### 2026-12-11

- Fix: works again after the Stripchat API change (the stream name is missing now, the model id is used instead).
- New: `--cdn` to choose the CDN domain, `auto` picks the first one that delivers.
- New: `--split-audio` for sound in Kodi inputstream.adaptive, each segment is fetched from the CDN only once.
- New: stream check, follows a restarted stream and ends playback cleanly when the stream is gone (`--no-stream-check` turns it off).
- New: `/proxy/health` endpoint for monitoring.
- New: playlists use relative URLs, so the proxy also works behind a reverse proxy.
- New: `--no-segment-cache` for comparison tests.
- New: `--source-ip` to send all requests from one local address, for machines with several network interfaces (suggested in #25).
- Fix: stream check, a restarted stream that keeps its own discontinuity count no longer doubles the discontinuity sequence (Kodi crashed on it).
- Fix: proxy URLs in the playlist carry the upstream file name (`<name>?url=...`). Newer FFmpeg versions (tested with 9.1) refuse HLS URLs without an allowed file extension, so FFmpeg 9 and players built on it, e.g. FFmpegDirect on Kodi 22, did not open the stream. Older versions work either way.

## Files

- **scp-standalone-v2.py**: The sc v2 proxy implementation. Handles v2 playlist decryption with key matching. Uses `keys.txt` for key storage in `pkey:pdkey` format.

- **keys.txt**: This file is essential. Stores keys in format `pkey:pdkey` (e.g., `Zeec...:ubah...`). The pkey determines which v2 PSCH line to use, pdkey decrypts the segments. Do not ask for keys.

## Quick Start / Usage

1. **Create keys.txt**: Create a `keys.txt` file in the same directory as the script with format `pkey:pdkey` (e.g., `Zeec...:ubah...`). Do not ask for active keys.

2. **Install Dependencies**: Ensure you have Python installed along with the `requests` library.

3. **Run the Proxy**:
   - **With a Default Username**: Start the proxy with a username to set a default stream:
  
     ```cmd
     python scp-standalone-v2.py <username> [--port <port>] [--host <host>]
     ```

   - **Without a Default Username**: Start the proxy without a username to enable dynamic requests:

     ```cmd
     python scp-standalone-v2.py [--port <port>] [--host <host>]
     ```

   - **Serve best quality only**: Add the `--best` flag:

     ```cmd
     python scp-standalone-v2.py <username> --best
     ```

4. **Access the Stream**:
   - Once the proxy is running, it will log the URL(s) for access.
   - For default streams (if username provided at startup): Use `http://<host>:<port>/` or the logged proxy URL.
   - For dynamic streams: Use `http://<host>:<port>/<username>` to fetch and stream for that username.
   - The proxy supports multiple concurrent connections.
   - Use in your app of choice that can handle HLS (HTTP Live Streaming) to access the stream.

5. **Compatibility**:
   - Some apps may need the .m3u8 file extension in the requested URL to function correctly. You can append `.m3u8` to the end of the stream URL after the username if needed.

6. **Verbosity**:
   - By default, the proxy runs in a non-verbose mode, suppressing standard HTTP request logs, only showing essential information.
   - To enable verbose logging, start the proxy with the `--verbose` flag.

## All Command Arguments

The proxy accepts the following command-line arguments:

- `<username>` (positional, optional): The username of the streamer to set as the default stream at startup. If provided, the proxy fetches the stream URL immediately and serves it for requests to the root path (`/`). If omitted, the proxy operates in dynamic mode, waiting for username-specific requests.

- `--port <port>` (optional, integer, default: 0): Specifies the port number for the proxy server to listen on. If set to 0 or omitted, the proxy automatically selects an available port.

- `--host <host>` (optional, string, default: '127.0.0.1'): Specifies the host address for the proxy server to bind to. Defaults to localhost (127.0.0.1) for local access.

- `--proxy <proxy_url>` (optional, string): Specifies a proxy URL to use for all HTTP/HTTPS requests (e.g., `socks4://ip:port` or `http://ip:port`). This is optional and allows routing traffic through a proxy server. Requires the `PySocks` library for SOCKS proxies.

- `--source-ip <ip>` (optional, string): Local IP address for all outgoing requests (Stripchat API and CDN). Useful with several network interfaces, e.g. LAN plus VPN, to choose the one that is used. Windows normally sends the traffic out of the interface that owns the address; on Linux this may need a matching routing rule (policy routing), otherwise the default route is used. The proxy exits at start if the address does not belong to the machine.

- `--best` (optional, flag): Forces the proxy to use the best quality playlist instead of the variants playlist. This serves a single high-quality stream directly, bypassing quality selection options. This may improve quality for some players (no switching).

- `--cdn <auto|com|net|org|media>` (optional, default: `auto`): CDN domain (doppiocdn.*) for the stream playlists. `auto` tries them in that order and keeps the first one that delivers, which also skips domains blocked in your country or by your DNS. A fixed value uses only that domain.

- `--split-audio` (optional, flag): Also lists the audio as its own track. Needed for sound with Kodi inputstream.adaptive. The player then requests every segment twice, the proxy fetches it from the CDN only once. Leave it off for other players.

- `--no-segment-cache` (optional, flag): With `--split-audio`, fetch every segment request from the CDN instead of sharing one download between the video and audio request. Only meant for comparison tests.

- `--no-stream-check` (optional, flag): Turns off the stream check. By default, when a stream playlist disappears, the proxy asks Stripchat for the stream status: if the model is still public (stream restarted), it follows the new playlist; otherwise (group show, private, offline) it tells the player that the stream has ended.

- `--verbose` (optional, flag): Enables verbose logging, which includes debug messages from the proxy handler in addition to standard info logs. Useful for troubleshooting.

- `-h` or `--help`: Displays help information about all available arguments.

## Features

- Automatically selects an available port if none is specified.
- Logs the streaming URL(s) for easy access.
- Handles decoding of scrambled playlist file urls by Stripchat.
- Supports both default and dynamic (via `http://<host>:<port>/<username>`) username requests.
- Allows setting a default stream at startup for convenience.
- Supports multiple concurrent connections for simultaneous users.
- Mimics browser-like behavior with appropriate headers.
- Optionally uses a proxy server for all requests.
- Picks a working CDN domain automatically (`--cdn auto`).
- Rewritten playlists use relative URLs, so the proxy also works behind a reverse proxy.
- `/proxy/health` endpoint for monitoring.
- Sound with Kodi inputstream.adaptive (`--split-audio`); every segment is still fetched from the CDN only once.
- Follows a restarted stream on its new server (continued numbering, standard HLS `#EXT-X-DISCONTINUITY`).
- Ends playback cleanly when the model goes to a group show, private or offline (standard HLS `#EXT-X-ENDLIST`), so the player stops instead of waiting.

## Health check

`GET /proxy/health` (or `HEAD /proxy/health`). The extra path part keeps it clear of usernames, which cannot contain a slash. It answers with `{"status": "ok", "uptime_seconds": 123}`. Useful for a Docker healthcheck or a monitoring tool like Uptime Kuma, e.g.:

```cmd
curl http://<host>:<port>/proxy/health
```

## Running behind a reverse proxy

The proxy is meant for private use in your own network. If you want TLS or a host name in front of it (e.g. for a browser extension on an https page), put it behind nginx or Caddy and keep access limited to your own network. The proxy itself has no authentication.

nginx example:

```nginx
location / {
    # Address and port of scp-standalone
    proxy_pass http://127.0.0.1:8099;
    proxy_buffering off;

    # Only your own network, nothing from outside
    allow 127.0.0.1;
    allow 192.168.0.0/16;
    deny all;
}
```

Because the playlists only contain relative URLs, it also works under a sub path (`location /scp/ { proxy_pass http://127.0.0.1:8099/; ... }`).

## License

For educational purposes only. Do not use for any commercial activities.
