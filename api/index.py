from enum import Enum
import ipaddress
import os
import socket
from urllib.parse import urlparse
from flask import Flask, request, jsonify
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import DownloadError

MAX_URL_LENGTH = 2048
MAX_PLAYLIST_ENTRIES = 50
MAX_FORMATS = 50
YTDLP_SOCKET_TIMEOUT = 15

_DEFAULT_ALLOWED_ORIGINS = [
    "http://127.0.0.1:5000",
    "http://localhost:5000",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
]

_env_origins = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS = [
    origin.strip() for origin in _env_origins.split(",") if origin.strip()
] or _DEFAULT_ALLOWED_ORIGINS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}})


# =====================================================================
# Extraction Finite State Machine
# =====================================================================

class ExtractionState(Enum):
    RECEIVED = "RECEIVED"
    VALIDATING_URL = "VALIDATING_URL"
    EXTRACTING_METADATA = "EXTRACTING_METADATA"
    PARSING_FORMATS = "PARSING_FORMATS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ExtractionFSM:
    """Explicit FSM governing the video metadata extraction lifecycle."""

    _VALID_TRANSITIONS = {
        ExtractionState.RECEIVED: {ExtractionState.VALIDATING_URL, ExtractionState.FAILED},
        ExtractionState.VALIDATING_URL: {ExtractionState.EXTRACTING_METADATA, ExtractionState.FAILED},
        ExtractionState.EXTRACTING_METADATA: {ExtractionState.PARSING_FORMATS, ExtractionState.FAILED},
        ExtractionState.PARSING_FORMATS: {ExtractionState.COMPLETED, ExtractionState.FAILED},
        ExtractionState.COMPLETED: set(),
        ExtractionState.FAILED: set(),
    }

    def __init__(self):
        self.state = ExtractionState.RECEIVED

    def transition_to(self, next_state: ExtractionState):
        allowed = self._VALID_TRANSITIONS.get(self.state, set())
        if next_state not in allowed:
            raise ValueError(f"Illegal transition from {self.state.value} to {next_state.value}")
        self.state = next_state

    def fail(self):
        if self.state not in (ExtractionState.COMPLETED, ExtractionState.FAILED):
            self.transition_to(ExtractionState.FAILED)


# =====================================================================
# SSRF & URL Validation
# =====================================================================

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "127.0.0.1",
    "::1",
    "0.0.0.0",
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
})


def _is_public_ip(ip_str: str) -> bool:
    """Return True only if ip_str is a globally routable public IP address."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _is_http_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def is_safe_url(url: object) -> bool:
    """Validate URL scheme, host, and resolved IPs against SSRF targets."""
    if not isinstance(url, str):
        return False

    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_URL_LENGTH:
        return False

    try:
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https"):
            return False

        if parsed.username or parsed.password:
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        normalized_host = hostname.rstrip(".").lower()
        if not normalized_host or normalized_host in _BLOCKED_HOSTNAMES:
            return False

        # Direct IP literal check
        try:
            ipaddress.ip_address(normalized_host)
            return _is_public_ip(normalized_host)
        except ValueError:
            pass

        # Resolve DNS and verify every returned address is public
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addr_infos = socket.getaddrinfo(
                normalized_host, port, type=socket.SOCK_STREAM
            )
        except OSError:
            return False

        if not addr_infos:
            return False

        for info in addr_infos:
            resolved_ip = info[4][0]
            if not _is_public_ip(resolved_ip):
                return False

        return True
    except Exception:
        return False


@app.route("/api/download", methods=["POST"])
def download_video():
    fsm = ExtractionFSM()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        fsm.fail()
        return jsonify({"error": "Invalid JSON body"}), 400

    video_url = data.get("videoUrl")
    if not isinstance(video_url, str) or not video_url.strip():
        fsm.fail()
        return jsonify({"error": "Video URL is required"}), 400

    video_url = video_url.strip()
    fsm.transition_to(ExtractionState.VALIDATING_URL)
    if not is_safe_url(video_url):
        fsm.fail()
        return jsonify({"error": "Invalid or disallowed URL scheme/host"}), 400

    try:
        fsm.transition_to(ExtractionState.EXTRACTING_METADATA)
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "no_color": True,
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "extract_flat": True,
            "socket_timeout": YTDLP_SOCKET_TIMEOUT,
            "retries": 2,
            "playlistend": MAX_PLAYLIST_ENTRIES,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
            if not info:
                fsm.fail()
                return jsonify({"error": "Could not extract video metadata"}), 404

            fsm.transition_to(ExtractionState.PARSING_FORMATS)

            # Playlist handling
            if "entries" in info and info["entries"]:
                video_list = []
                for entry in info["entries"]:
                    if len(video_list) >= MAX_PLAYLIST_ENTRIES:
                        break
                    if isinstance(entry, dict):
                        entry_url = entry.get("url")
                        entry_thumb = entry.get("thumbnail")
                        video_list.append({
                            "title": entry.get("title"),
                            "url": entry_url if _is_http_url(entry_url) else None,
                            "thumbnail": entry_thumb if _is_http_url(entry_thumb) else None,
                            "duration": entry.get("duration"),
                        })

                response_data = {
                    "is_playlist": True,
                    "playlist_title": info.get("title"),
                    "source": info.get("extractor_key", "N/A"),
                    "videos": video_list,
                }
                fsm.transition_to(ExtractionState.COMPLETED)
                return jsonify(response_data)

            # Single video handling
            ydl_opts_single = {
                "quiet": True,
                "no_warnings": True,
                "no_color": True,
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "noplaylist": True,
                "socket_timeout": YTDLP_SOCKET_TIMEOUT,
                "retries": 2,
            }

            with yt_dlp.YoutubeDL(ydl_opts_single) as ydl_single:
                single_info = ydl_single.extract_info(video_url, download=False)
                formats_to_send = []
                if isinstance(single_info, dict) and "formats" in single_info:
                    for f in single_info["formats"]:
                        if len(formats_to_send) >= MAX_FORMATS:
                            break
                        if not isinstance(f, dict):
                            continue
                        fmt_url = f.get("url")
                        filesize = f.get("filesize") or f.get("filesize_approx")
                        if _is_http_url(fmt_url) and filesize:
                            formats_to_send.append({
                                "format_id": f.get("format_id"),
                                "ext": f.get("ext"),
                                "resolution": f.get("resolution"),
                                "url": fmt_url,
                                "filesize": filesize,
                                "format_note": f.get("format_note"),
                            })

                if not formats_to_send:
                    fsm.fail()
                    return jsonify({"error": "No downloadable formats found for this media"}), 404

                thumb = single_info.get("thumbnail")
                response_data = {
                    "is_playlist": False,
                    "title": single_info.get("title", "No title"),
                    "thumbnail": thumb if _is_http_url(thumb) else None,
                    "source": single_info.get("extractor_key", "N/A"),
                    "formats": formats_to_send,
                }
                fsm.transition_to(ExtractionState.COMPLETED)
                return jsonify(response_data)

    except DownloadError:
        fsm.fail()
        return jsonify({"error": "Media unavailable (private, region-locked, or unsupported site)"}), 502

    except Exception:
        fsm.fail()
        return jsonify({"error": "An internal error occurred during extraction"}), 500


if __name__ == "__main__":
    is_debug = os.getenv("FLASK_DEBUG", "0").lower() in ("1", "true")
    app.run(debug=is_debug, port=5000)
