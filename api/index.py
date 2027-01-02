"""Anyhola Flask API for SSRF-hardened yt-dlp media metadata and format extraction."""

from __future__ import annotations

from enum import Enum
import ipaddress
import os
from pathlib import Path
import socket
from typing import Any
from urllib.parse import urlparse

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import DownloadError

BASE_DIR = Path(__file__).resolve().parent.parent

MAX_URL_LENGTH = 2048
MAX_PLAYLIST_ENTRIES = 50
MAX_FORMATS = 40
YTDLP_SOCKET_TIMEOUT = 15

CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_DEFAULT_ALLOWED_ORIGINS = [
    "http://127.0.0.1:5000",
    "http://localhost:5000",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
]


def _build_allowed_origins() -> list[str]:
    env_origins = os.getenv("ALLOWED_ORIGINS", "")
    origins = [origin.strip() for origin in env_origins.split(",") if origin.strip()]
    if not origins:
        origins = list(_DEFAULT_ALLOWED_ORIGINS)
    vercel_url = os.getenv("VERCEL_URL", "").strip()
    if vercel_url:
        candidate = vercel_url if vercel_url.startswith("http") else f"https://{vercel_url}"
        if candidate not in origins:
            origins.append(candidate)
    return origins


ALLOWED_ORIGINS = _build_allowed_origins()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}})


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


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

    def __init__(self) -> None:
        self.state = ExtractionState.RECEIVED

    def transition_to(self, next_state: ExtractionState) -> ExtractionState:
        allowed = self._VALID_TRANSITIONS.get(self.state, set())
        if next_state not in allowed:
            raise ValueError(f"Illegal transition from {self.state.value} to {next_state.value}")
        self.state = next_state
        return self.state

    def fail(self) -> None:
        if self.state not in (ExtractionState.COMPLETED, ExtractionState.FAILED):
            self.transition_to(ExtractionState.FAILED)


# =====================================================================
# SSRF & URL Validation
# =====================================================================

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "169.254.169.254",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)


def _is_public_ip(ip_str: str) -> bool:
    """Return True only if ip_str is a globally routable public IP address."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NETWORK:
        return False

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
        if (
            not normalized_host
            or normalized_host in _BLOCKED_HOSTNAMES
            or normalized_host.endswith((".local", ".internal", ".localhost"))
        ):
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
            addr_infos = socket.getaddrinfo(normalized_host, port, type=socket.SOCK_STREAM)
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


# =====================================================================
# Format Normalization & Ranking
# =====================================================================

_SKIPPED_EXTENSIONS = frozenset({"mhtml", "jpg", "jpeg", "png", "webp", "vtt", "srv1", "srv2", "srv3", "ttml"})
_PREFERRED_EXT_RANK = {"mp4": 3, "m4a": 3, "webm": 2, "mp3": 2, "opus": 1}


def _classify_format(fmt: dict[str, Any]) -> str | None:
    ext = str(fmt.get("ext") or "").lower()
    if ext in _SKIPPED_EXTENSIONS:
        return None
    vcodec = fmt.get("vcodec")
    acodec = fmt.get("acodec")
    has_video = bool(vcodec) and vcodec != "none"
    has_audio = bool(acodec) and acodec != "none"

    if has_video and has_audio:
        return "video+audio"
    if has_video:
        return "video"
    if has_audio:
        return "audio"

    # Some extractors omit vcodec/acodec on direct progressive files (e.g., direct mp4)
    if ext in ("mp4", "webm", "mov", "mkv", "flv"):
        return "video+audio"
    if ext in ("m4a", "mp3", "ogg", "opus", "wav", "flac"):
        return "audio"
    return None


def _is_direct_http_protocol(protocol: str) -> bool:
    proto = protocol.lower()
    return proto in ("", "http", "https")


def select_formats(info: dict[str, Any], *, max_formats: int = MAX_FORMATS) -> list[dict[str, Any]]:
    """Filter, classify, and rank yt-dlp formats best-first without dropping sizeless streams."""
    raw_formats = info.get("formats")
    if not isinstance(raw_formats, list) or not raw_formats:
        direct_url = info.get("url")
        if _is_http_url(direct_url):
            raw_formats = [info]
        else:
            return []

    direct_candidates: list[dict[str, Any]] = []
    manifest_candidates: list[dict[str, Any]] = []

    for f in raw_formats:
        if not isinstance(f, dict):
            continue
        fmt_url = f.get("url")
        if not _is_http_url(fmt_url):
            continue
        kind = _classify_format(f)
        if kind is None:
            continue

        ext = str(f.get("ext") or "mp4").lower()
        protocol = str(f.get("protocol") or "https").lower()
        height = f.get("height")
        width = f.get("width")
        resolution = f.get("resolution")
        if not resolution or resolution == "audio only":
            if height and width:
                resolution = f"{width}x{height}"
            elif height:
                resolution = f"{height}p"
            elif kind == "audio":
                resolution = "audio only"
            else:
                resolution = None

        filesize = f.get("filesize") or f.get("filesize_approx")
        entry = {
            "format_id": str(f.get("format_id") or ""),
            "ext": ext,
            "kind": kind,
            "has_video": kind in ("video+audio", "video"),
            "has_audio": kind in ("video+audio", "audio"),
            "resolution": resolution,
            "height": int(height) if isinstance(height, (int, float)) else 0,
            "fps": f.get("fps"),
            "tbr": float(f.get("tbr") or 0.0),
            "abr": float(f.get("abr") or 0.0),
            "filesize": int(filesize) if isinstance(filesize, (int, float)) and filesize > 0 else None,
            "format_note": f.get("format_note"),
            "protocol": protocol,
            "url": fmt_url,
        }

        if _is_direct_http_protocol(protocol):
            direct_candidates.append(entry)
        else:
            manifest_candidates.append(entry)

    # Prefer direct progressive/media URLs; fall back to HLS/DASH manifests only if none exist
    pool = direct_candidates if direct_candidates else manifest_candidates
    kind_order = {"video+audio": 0, "video": 1, "audio": 2}

    pool.sort(
        key=lambda item: (
            kind_order.get(item["kind"], 9),
            -item["height"],
            -_PREFERRED_EXT_RANK.get(item["ext"], 0),
            -item["tbr"],
            -item["abr"],
        )
    )

    # Deduplicate same (kind, ext, height, format_note) keeping highest bitrate first
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, int, str]] = set()
    for item in pool:
        key = (item["kind"], item["ext"], item["height"], str(item.get("format_note") or ""))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(
            {
                "format_id": item["format_id"],
                "ext": item["ext"],
                "kind": item["kind"],
                "has_video": item["has_video"],
                "has_audio": item["has_audio"],
                "resolution": item["resolution"],
                "height": item["height"] or None,
                "filesize": item["filesize"],
                "format_note": item["format_note"],
                "protocol": item["protocol"],
                "url": item["url"],
            }
        )
        if len(deduped) >= max_formats:
            break

    return deduped


# =====================================================================
# Routes
# =====================================================================


@app.route("/", methods=["GET"])
def serve_index():
    return send_from_directory(str(BASE_DIR), "index.html")


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "yt_dlp": yt_dlp.version.__version__})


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
        return jsonify({"error": "Invalid or disallowed URL scheme or host"}), 400

    try:
        fsm.transition_to(ExtractionState.EXTRACTING_METADATA)
        # Single-pass extraction: flat only inside playlists, full formats on single videos
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "no_color": True,
            "extract_flat": "in_playlist",
            "socket_timeout": YTDLP_SOCKET_TIMEOUT,
            "retries": 2,
            "playlistend": MAX_PLAYLIST_ENTRIES,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
            if not isinstance(info, dict):
                fsm.fail()
                return jsonify({"error": "Could not extract video metadata"}), 404

            fsm.transition_to(ExtractionState.PARSING_FORMATS)

            # Playlist response
            if info.get("_type") == "playlist" or (isinstance(info.get("entries"), list) and info["entries"]):
                video_list = []
                for entry in info.get("entries") or []:
                    if len(video_list) >= MAX_PLAYLIST_ENTRIES:
                        break
                    if not isinstance(entry, dict):
                        continue
                    entry_url = entry.get("webpage_url") or entry.get("url")
                    entry_thumb = entry.get("thumbnail")
                    if not entry_thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
                        first_t = entry["thumbnails"][0]
                        if isinstance(first_t, dict):
                            entry_thumb = first_t.get("url")
                    video_list.append(
                        {
                            "title": entry.get("title") or "Untitled video",
                            "url": entry_url if _is_http_url(entry_url) else None,
                            "thumbnail": entry_thumb if _is_http_url(entry_thumb) else None,
                            "duration": entry.get("duration"),
                        }
                    )

                if not video_list:
                    fsm.fail()
                    return jsonify({"error": "Playlist contains no accessible videos"}), 404

                response_data = {
                    "is_playlist": True,
                    "playlist_title": info.get("title") or "Playlist",
                    "source": info.get("extractor_key", "N/A"),
                    "videos": video_list,
                }
                fsm.transition_to(ExtractionState.COMPLETED)
                return jsonify(response_data)

            # Single video response
            formats_to_send = select_formats(info, max_formats=MAX_FORMATS)
            if not formats_to_send:
                fsm.fail()
                return jsonify({"error": "No downloadable formats found for this media"}), 404

            thumb = info.get("thumbnail")
            response_data = {
                "is_playlist": False,
                "title": info.get("title", "No title"),
                "thumbnail": thumb if _is_http_url(thumb) else None,
                "duration": info.get("duration"),
                "source": info.get("extractor_key", "N/A"),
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
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=is_debug)
