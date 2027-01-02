# Anyhola

Web video and audio stream extractor powered by Flask and `yt-dlp`, ready to run locally or deploy on Vercel.

## Capabilities

- Single-pass `yt-dlp` metadata extraction (`extract_flat="in_playlist"`) supporting both individual media URLs and playlists.
- Format classification and ranking (`Video + Audio` first, followed by `Audio Only` and `Video Only`, sorted by resolution and bitrate) without discarding streams that omit `filesize`.
- Explicit backend `ExtractionFSM` (`RECEIVED -> VALIDATING_URL -> EXTRACTING_METADATA -> PARSING_FORMATS -> COMPLETED | FAILED`) and explicit frontend `UIState` FSM.
- SSRF validation rejecting non-HTTP(S) schemes, embedded credentials, loopback, RFC 1918 private networks, RFC 6598 CGNAT (`100.64.0.0/10`), link-local metadata endpoints, and DNS records resolving to non-public IPs.
- Interactive playlist view where selecting any item fetches its downloadable formats directly inside the UI.

## Local Usage

```bash
git clone https://github.com/0xlazorr/Anyhola.git
cd Anyhola
pip install -r requirements.txt
python api/index.py
```

Open `http://127.0.0.1:5000` in your browser. For production WSGI serving:

```bash
gunicorn -b 127.0.0.1:5000 api.index:app
```

## API Endpoints

- `GET /`: serves the web interface (`index.html`).
- `GET /api/health`: returns service status and installed `yt-dlp` version.
- `POST /api/download`: accepts `{"videoUrl": "https://..."}` and returns either playlist entries or ranked format metadata.

Configure allowed CORS origins via `ALLOWED_ORIGINS` (comma-separated). On Vercel, `VERCEL_URL` is added automatically.

## Testing

```bash
pip install -r requirements.txt pytest
pytest -v
```

## License

MIT License. See [LICENSE](LICENSE).
