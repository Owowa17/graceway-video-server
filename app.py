
import asyncio
import hmac
import json
import logging
import os
import re
import socket
import subprocess
import tempfile
import textwrap
import time
import uuid
import urllib.request
import urllib.error

from urllib.parse import urlparse
from ipaddress import ip_address

from flask import Flask, request, jsonify, send_from_directory

# =====================================================
# GRACEWAY & HEALING MINISTRIES
# COMPLETE VIDEO SERVER
# VERSION 3.0.0
# =====================================================

# =====================================================
# APP & LOGGING INIT
# =====================================================

app = Flask(__name__)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)

logger = logging.getLogger(__name__)

app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

# =====================================================
# OPTIONAL EDGE TTS + GOOGLE TTS FALLBACK
# =====================================================

edge_tts = None
gtts_module = None

try:
    import edge_tts

    try:
        import edge_tts.constants as _tts_constants
        import edge_tts.communicate as _tts_communicate

        _NEW_WSS = (
            "wss://api.msedgeservices.com/"
            "tts/cognitiveservices/websocket/v1"
        )

        _tts_constants.WSS_URL = _NEW_WSS
        _tts_communicate.WSS_URL = _NEW_WSS

        logger.info("Edge TTS endpoint patched.")

    except Exception as patch_err:
        logger.warning(
            "Edge TTS endpoint patch skipped: %s",
            patch_err
        )

except ImportError:
    edge_tts = None
    logger.warning("edge-tts is not installed.")

try:
    from gtts import gTTS

    gtts_module = gTTS

except ImportError:
    gtts_module = None
    logger.warning("gTTS fallback is not installed.")

# =====================================================
# CONFIGURATION
# =====================================================

VIDEO_DIR = os.environ.get(
    "VIDEO_DIR",
    "/tmp/graceway-videos"
)

os.makedirs(VIDEO_DIR, exist_ok=True)

PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL",
    "https://graceway-video-server.onrender.com"
).rstrip("/")

BACKGROUND_URL = os.environ.get(
    "BACKGROUND_VIDEO_URL",
    "https://raw.githubusercontent.com/mediaelement/mediaelement-files/master/big_buck_bunny.mp4"
).strip()

LOGO_URL = os.environ.get(
    "LOGO_URL",
    "https://raw.githubusercontent.com/Owowa17/graceway-ministries-app/main/assets/icon.png"
).strip()

FONT = os.environ.get(
    "FONT_PATH",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
)

API_TOKEN = os.environ.get(
    "GRACEWAY_API_TOKEN",
    ""
).strip()

MAX_BACKGROUND_SIZE = 200 * 1024 * 1024
MAX_AUDIO_SIZE = 50 * 1024 * 1024
MAX_LOGO_SIZE = 5 * 1024 * 1024

MAX_TTS_CHARACTERS = 3000
MAX_CAPTION_CHARACTERS = 600

RENDER_TIMEOUT = 600
DOWNLOAD_TIMEOUT = 90
FILE_MAX_AGE_SECONDS = 3600

# =====================================================
# COMMON RESPONSES
# =====================================================

def success(data, status=200):
    return jsonify({
        "status": "success",
        **data
    }), status


def failure(message, status=400):
    return jsonify({
        "status": "error",
        "message": str(message)
    }), status


# =====================================================
# API AUTHENTICATION
# =====================================================

def require_api_token():

    if not API_TOKEN:

        return failure(
            "Server authentication is not configured. "
            "Set GRACEWAY_API_TOKEN on Render.",
            503
        )

    supplied = request.headers.get(
        "X-App-Token",
        ""
    )

    if not hmac.compare_digest(
        supplied,
        API_TOKEN
    ):

        return failure(
            "Unauthorized. Invalid or missing API token.",
            401
        )

    return None


# =====================================================
# FILE CLEANUP
# =====================================================

def cleanup_old_files(
    max_age_seconds=FILE_MAX_AGE_SECONDS
):

    now = time.time()

    try:

        for name in os.listdir(VIDEO_DIR):

            path = os.path.join(
                VIDEO_DIR,
                name
            )

            if os.path.isfile(path):

                age = now - os.path.getmtime(path)

                if age > max_age_seconds:

                    try:
                        os.remove(path)

                    except OSError:
                        pass

    except OSError:
        pass


# =====================================================
# LOCAL AUDIO RESOLUTION
# =====================================================

def resolve_local_audio_url(audio_url):

    """
    Match /audio/<uuid>.mp3 regardless of hostname.

    This allows /render to reuse locally generated
    TTS audio instead of downloading it over HTTP.
    """

    try:

        parsed = urlparse(audio_url)

        path = parsed.path or ""

        if path.startswith("/audio/"):

            filename = path[
                len("/audio/"):
            ].split("?")[0]

            if re.fullmatch(
                r"[a-f0-9-]{36}\.mp3",
                filename
            ):

                local_path = os.path.join(
                    VIDEO_DIR,
                    filename
                )

                if (
                    os.path.isfile(local_path)
                    and os.path.getsize(local_path) > 1000
                ):

                    return local_path

    except Exception:
        pass

    return None


# =====================================================
# URL AND NETWORK VALIDATION
# =====================================================

def validate_download_url(url, label):

    if not url:

        raise ValueError(
            label + ": Download URL is missing."
        )

    parsed = urlparse(url)

    if parsed.scheme != "https":

        raise ValueError(
            label + ": Only HTTPS URLs are allowed."
        )

    if not parsed.hostname:

        raise ValueError(
            label + ": Invalid hostname."
        )

    if parsed.username or parsed.password:

        raise ValueError(
            label + ": URLs containing credentials are forbidden."
        )

    hostname = parsed.hostname.lower()

    if hostname == "localhost":

        raise ValueError(
            label + ": Localhost is not allowed."
        )

    try:

        address = ip_address(hostname)

        if not address.is_global:

            raise ValueError(
                label + ": Private IP addresses are forbidden."
            )

    except ValueError as error:

        if "forbidden" in str(error):
            raise

    try:

        addresses = socket.getaddrinfo(
            hostname,
            parsed.port or 443,
            type=socket.SOCK_STREAM
        )

        if not addresses:

            raise ValueError(
                label + ": Hostname could not be resolved."
            )

        for address_info in addresses:

            resolved = ip_address(
                address_info[4][0]
            )

            if not resolved.is_global:

                raise ValueError(
                    label + ": Host resolves to a non-public IP."
                )

    except socket.gaierror as error:

        raise ValueError(
            label + ": DNS lookup failed: " + str(error)
        )

    return parsed


class SafeRedirectHandler(
    urllib.request.HTTPRedirectHandler
):

    def redirect_request(
        self,
        req,
        fp,
        code,
        msg,
        headers,
        newurl
    ):

        validate_download_url(
            newurl,
            "REDIRECT"
        )

        return super().redirect_request(
            req,
            fp,
            code,
            msg,
            headers,
            newurl
        )


# =====================================================
# SAFE FILE DOWNLOAD
# =====================================================

def download_file(
    url,
    destination,
    max_size,
    label
):

    validate_download_url(
        url,
        label
    )

    opener = urllib.request.build_opener(
        SafeRedirectHandler()
    )

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GracewayVideoServer/3.0",
            "Accept": "*/*"
        }
    )

    total = 0

    try:

        with opener.open(
            req,
            timeout=DOWNLOAD_TIMEOUT
        ) as response:

            content_type = response.headers.get(
                "Content-Type",
                ""
            ).lower()

            if "text/html" in content_type:

                raise ValueError(
                    label + ": URL returned HTML, not media."
                )

            content_length = response.headers.get(
                "Content-Length"
            )

            if (
                content_length
                and int(content_length) > max_size
            ):

                raise ValueError(
                    label + ": File exceeds the size limit."
                )

            with open(destination, "wb") as output:

                while True:

                    chunk = response.read(
                        1024 * 1024
                    )

                    if not chunk:
                        break

                    total += len(chunk)

                    if total > max_size:

                        raise ValueError(
                            label + ": File exceeds the size limit."
                        )

                    output.write(chunk)

        if total == 0:

            raise RuntimeError(
                label + ": Downloaded file is empty."
            )

        app.logger.info(
            "%s downloaded: %s bytes",
            label,
            total
        )

        return total

    except urllib.error.HTTPError as error:

        raise RuntimeError(
            label
            + " HTTP error "
            + str(error.code)
            + ": "
            + str(error.reason)
        )

    except urllib.error.URLError as error:

        raise RuntimeError(
            label
            + " connection failed: "
            + str(error.reason)
        )


# =====================================================
# FFMPEG UTILITIES
# =====================================================

def executable_available(name):

    try:

        result = subprocess.run(
            [name, "-version"],
            capture_output=True,
            text=True,
            timeout=15
        )

        return result.returncode == 0

    except Exception:
        return False


def validate_media_file(path, label):

    if not os.path.isfile(path):

        raise RuntimeError(
            label + ": File does not exist."
        )

    if os.path.getsize(path) < 100:

        raise RuntimeError(
            label + ": File is empty or invalid."
        )

    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries",
            "format=format_name,duration",
            "-show_entries",
            "stream=codec_type,codec_name",
            "-of", "json",
            path
        ],
        capture_output=True,
        text=True,
        timeout=60
    )

    if result.returncode != 0:

        raise RuntimeError(
            label
            + " validation failed: "
            + result.stderr[-2000:]
        )

    try:

        info = json.loads(
            result.stdout
        )

    except Exception:

        raise RuntimeError(
            label + ": Invalid FFprobe response."
        )

    streams = info.get(
        "streams",
        []
    )

    if not streams:

        raise RuntimeError(
            label + ": No media streams found."
        )

    stream_types = [
        stream.get("codec_type")
        for stream in streams
    ]

    if (
        label == "BACKGROUND VIDEO"
        and "video" not in stream_types
    ):

        raise RuntimeError(
            "Background file has no video stream."
        )

    elif (
        label == "NARRATION AUDIO"
        and "audio" not in stream_types
    ):

        raise RuntimeError(
            "Narration file has no audio stream."
        )

    elif label == "GENERATED VIDEO":

        if "video" not in stream_types:

            raise RuntimeError(
                "Generated file has no video stream."
            )

        if "audio" not in stream_types:

            raise RuntimeError(
                "Generated file has no audio stream."
            )

    return info


def prepare_text(value, width, limit):

    value = str(value or "").strip()[:limit]

    if not value:
        return ""

    return "\n".join(
        textwrap.wrap(
            value,
            width=width,
            break_long_words=True,
            break_on_hyphens=True
        )
    )


def escape_filter_path(value):

    value = str(value)

    replacements = {
        "\\": "\\\\",
        ":": "\\:",
        "'": "\\'",
        ",": "\\,",
        "[": "\\[",
        "]": "\\]",
        ";": "\\;"
    }

    for old, new in replacements.items():

        value = value.replace(
            old,
            new
        )

    return value


# =====================================================
# HEALTH CHECK
# =====================================================

@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():

    ffmpeg_ok = executable_available(
        "ffmpeg"
    )

    ffprobe_ok = executable_available(
        "ffprobe"
    )

    return jsonify({

        "status": (
            "success"
            if ffmpeg_ok and ffprobe_ok
            else "degraded"
        ),

        "message": "Graceway Video Server",

        "version": "3.0.0",

        "tts_available": (
            edge_tts is not None
            or gtts_module is not None
        ),

        "edge_tts_available": (
            edge_tts is not None
        ),

        "gtts_fallback_available": (
            gtts_module is not None
        ),

        "ffmpeg_available": ffmpeg_ok,

        "ffprobe_available": ffprobe_ok,

        "authentication_configured": bool(
            API_TOKEN
        )

    }), 200


# =====================================================
# NATURAL GRACEWAY TEXT-TO-SPEECH
# EDGE TTS + GOOGLE TTS FALLBACK
# =====================================================

@app.route("/tts", methods=["POST"])
def generate_tts():

    # 1. Authentication

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    # 2. Engine availability

    if edge_tts is None and gtts_module is None:

        return failure(
            "No TTS engine is installed.",
            503
        )

    cleanup_old_files()

    # 3. Read JSON

    data = request.get_json(
        silent=True
    )

    if not isinstance(data, dict):

        return failure(
            "A valid JSON body is required."
        )

    text = str(
        data.get("text") or ""
    ).strip()

    voice = str(
        data.get("voice")
        or "en-NG-EzinneNeural"
    ).strip()

    if not text:

        return failure(
            "Text is required."
        )

    if len(text) > MAX_TTS_CHARACTERS:

        return failure(
            "Text exceeds the "
            + str(MAX_TTS_CHARACTERS)
            + " character limit."
        )

    if (
        len(voice) > 100
        or not re.fullmatch(
            r"[A-Za-z0-9_-]+",
            voice
        )
    ):

        return failure(
            "Invalid voice name."
        )

    # 4. Natural speaking controls

    rate = str(
        data.get("rate") or "-5%"
    ).strip()

    pitch = str(
        data.get("pitch") or "+0Hz"
    ).strip()

    volume = str(
        data.get("volume") or "+0%"
    ).strip()

    if not re.fullmatch(
        r"[+-]\d{1,2}%",
        rate
    ):

        return failure(
            "Invalid speaking rate."
        )

    if not re.fullmatch(
        r"[+-]\d{1,3}Hz",
        pitch
    ):

        return failure(
            "Invalid voice pitch."
        )

    if not re.fullmatch(
        r"[+-]\d{1,2}%",
        volume
    ):

        return failure(
            "Invalid voice volume."
        )

    rate_value = int(
        rate[:-1]
    )

    pitch_value = int(
        pitch[:-2]
    )

    volume_value = int(
        volume[:-1]
    )

    if not -20 <= rate_value <= 20:

        return failure(
            "Speaking rate must be between -20% and +20%."
        )

    if not -100 <= pitch_value <= 100:

        return failure(
            "Pitch must be between -100Hz and +100Hz."
        )

    if not -20 <= volume_value <= 20:

        return failure(
            "Volume must be between -20% and +20%."
        )

    # 5. Unique MP3 filename

    audio_file = (
        str(uuid.uuid4())
        + ".mp3"
    )

    audio_path = os.path.join(
        VIDEO_DIR,
        audio_file
    )

    engine_used = None
    errors = []

    # 6. Microsoft Edge Neural TTS

    if edge_tts is not None:

        try:

            async def create_edge_audio():

                communicate = edge_tts.Communicate(
                    text=text,
                    voice=voice,
                    rate=rate,
                    pitch=pitch,
                    volume=volume
                )

                await communicate.save(
                    audio_path
                )

            asyncio.run(
                create_edge_audio()
            )

            if (
                os.path.isfile(audio_path)
                and os.path.getsize(audio_path) > 1000
            ):

                engine_used = "edge-tts"

            else:

                raise RuntimeError(
                    "Edge TTS returned empty audio."
                )

        except Exception as err:

            errors.append(
                "Edge-TTS: " + str(err)
            )

            app.logger.warning(
                "Edge TTS failed, trying fallback: %s",
                err
            )

            if os.path.exists(audio_path):

                try:
                    os.remove(audio_path)

                except OSError:
                    pass

    # 7. Google TTS fallback

    if (
        engine_used is None
        and gtts_module is not None
    ):

        try:

            tts = gtts_module(
                text=text,
                lang="en",
                slow=False
            )

            tts.save(
                audio_path
            )

            if (
                os.path.isfile(audio_path)
                and os.path.getsize(audio_path) > 1000
            ):

                engine_used = "gtts"

            else:

                raise RuntimeError(
                    "gTTS returned empty audio."
                )

        except Exception as err:

            errors.append(
                "gTTS: " + str(err)
            )

            app.logger.warning(
                "gTTS fallback failed: %s",
                err
            )

            if os.path.exists(audio_path):

                try:
                    os.remove(audio_path)

                except OSError:
                    pass

    # 8. Final validation

    if engine_used is None:

        if os.path.exists(audio_path):

            try:
                os.remove(audio_path)

            except OSError:
                pass

        return failure(
            "All TTS engines failed: "
            + " | ".join(errors),
            500
        )

    # 9. Audio URL

    audio_url = (
        PUBLIC_BASE_URL
        + "/audio/"
        + audio_file
    )

    app.logger.info(
        "Graceway TTS generated via %s: %s",
        engine_used,
        audio_file
    )

    # 10. Compatible response

    return success({

        "audio_url": audio_url,

        "audio_file": audio_file,

        "voice": voice,

        "engine": engine_used,

        "rate": rate,

        "pitch": pitch,

        "volume": volume

    })


# =====================================================
# VIDEO RENDER ENGINE
# =====================================================

@app.route("/render", methods=["POST"])
def render():

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    if not executable_available("ffmpeg"):

        return failure(
            "FFmpeg is not installed.",
            503
        )

    if not executable_available("ffprobe"):

        return failure(
            "FFprobe is not installed.",
            503
        )

    cleanup_old_files()

    data = request.get_json(
        silent=True
    )

    if not isinstance(data, dict):

        return failure(
            "A valid JSON body is required."
        )

    title = str(
        data.get("title") or "Daily Grace"
    ).strip()[:120]

    caption = str(
        data.get("text") or ""
    ).strip()[:MAX_CAPTION_CHARACTERS]

    audio_url = str(
        data.get("audio_url") or ""
    ).strip()

    if not caption:

        return failure(
            "Video caption is required."
        )

    if not audio_url:

        return failure(
            "Narration audio URL is required."
        )

    video_id = str(
        uuid.uuid4()
    )

    output_file = (
        video_id + ".mp4"
    )

    output_path = os.path.join(
        VIDEO_DIR,
        output_file
    )

    try:

        with tempfile.TemporaryDirectory() as temp_dir:

            background_file = os.path.join(
                temp_dir,
                "background.mp4"
            )

            default_audio_file = os.path.join(
                temp_dir,
                "audio.mp3"
            )

            logo_file = os.path.join(
                temp_dir,
                "logo.png"
            )

            title_file = os.path.join(
                temp_dir,
                "title.txt"
            )

            caption_file = os.path.join(
                temp_dir,
                "caption.txt"
            )

            # 1. Background video

            app.logger.info(
                "Downloading background video."
            )

            download_file(
                BACKGROUND_URL,
                background_file,
                MAX_BACKGROUND_SIZE,
                "BACKGROUND VIDEO"
            )

            validate_media_file(
                background_file,
                "BACKGROUND VIDEO"
            )

            # 2. Narration audio

            local_audio = resolve_local_audio_url(
                audio_url
            )

            if local_audio:

                app.logger.info(
                    "Using local TTS audio: %s",
                    local_audio
                )

                audio_file = local_audio

                validate_media_file(
                    audio_file,
                    "NARRATION AUDIO"
                )

            else:

                app.logger.info(
                    "Downloading external narration audio."
                )

                audio_file = default_audio_file

                download_file(
                    audio_url,
                    audio_file,
                    MAX_AUDIO_SIZE,
                    "NARRATION AUDIO"
                )

                validate_media_file(
                    audio_file,
                    "NARRATION AUDIO"
                )

            # 3. Graceway logo

            has_logo = False

            if LOGO_URL:

                try:

                    download_file(
                        LOGO_URL,
                        logo_file,
                        MAX_LOGO_SIZE,
                        "LOGO"
                    )

                    has_logo = (
                        os.path.isfile(logo_file)
                        and os.path.getsize(logo_file) > 0
                    )

                except Exception as error:

                    app.logger.warning(
                        "Logo unavailable; continuing without it: %s",
                        error
                    )

            # 4. Text overlays

            with open(
                title_file,
                "w",
                encoding="utf-8"
            ) as file:

                file.write(
                    prepare_text(
                        title,
                        20,
                        120
                    )
                )

            with open(
                caption_file,
                "w",
                encoding="utf-8"
            ) as file:

                file.write(
                    prepare_text(
                        caption,
                        30,
                        MAX_CAPTION_CHARACTERS
                    )
                )

            if not os.path.isfile(FONT):

                raise RuntimeError(
                    "Font file not found: " + FONT
                )

            font_path = escape_filter_path(
                FONT
            )

            title_path = escape_filter_path(
                title_file
            )

            caption_path = escape_filter_path(
                caption_file
            )

            # 5. Video filter

            video_filter = (

                "[0:v]"

                "scale=720:1280:"
                "force_original_aspect_ratio=increase,"

                "crop=720:1280,"
                "setsar=1,"
                "fps=30,"

                f"drawtext=fontfile='{font_path}':"
                f"textfile='{title_path}':"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=46:"
                "x=(w-text_w)/2:"
                "y=180:"
                "box=1:"
                "boxcolor=black@0.55:"
                "boxborderw=20,"

                f"drawtext=fontfile='{font_path}':"
                f"textfile='{caption_path}':"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=25:"
                "line_spacing=12:"
                "x=(w-text_w)/2:"
                "y=h-text_h-180:"
                "box=1:"
                "boxcolor=black@0.45:"
                "boxborderw=15[bg];"

            )

            # 6. FFmpeg command

            command = [

                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",

                "-stream_loop", "-1",
                "-i", background_file

            ]

            if has_logo:

                command.extend([
                    "-loop", "1",
                    "-i", logo_file
                ])

                video_filter += (

                    "[1:v]"
                    "scale=90:-1[logo];"

                    "[bg][logo]"
                    "overlay=W-w-24:24:"
                    "shortest=1[out]"

                )

                audio_input_index = "2:a:0"

            else:

                video_filter += (
                    "[bg]null[out]"
                )

                audio_input_index = "1:a:0"

            command.extend([

                "-i", audio_file,

                "-filter_complex",
                video_filter,

                "-map", "[out]",

                "-map", audio_input_index,

                "-c:v", "libx264",

                "-preset", "ultrafast",

                "-crf", "27",

                "-threads", "1",

                "-c:a", "aac",

                "-b:a", "128k",

                "-pix_fmt", "yuv420p",

                "-shortest",

                "-movflags", "+faststart",

                output_path

            ])

            # 7. Render

            app.logger.info(
                "Starting Graceway FFmpeg rendering."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=RENDER_TIMEOUT
            )

            if result.returncode != 0:

                raise RuntimeError(
                    "FFmpeg failed: "
                    + result.stderr[-5000:]
                )

            if (
                not os.path.isfile(output_path)
                or os.path.getsize(output_path) < 1000
            ):

                raise RuntimeError(
                    "Generated video is empty or invalid."
                )

            validate_media_file(
                output_path,
                "GENERATED VIDEO"
            )

            app.logger.info(
                "Graceway video rendered: %s",
                video_id
            )

        video_url = (
            PUBLIC_BASE_URL
            + "/videos/"
            + output_file
        )

        return success({

            "video_id": video_id,

            "video_url": video_url

        })

    except subprocess.TimeoutExpired:

        if os.path.exists(output_path):

            os.remove(output_path)

        app.logger.exception(
            "Video rendering timed out."
        )

        return failure(
            "Video rendering timed out. "
            "Try a shorter narration.",
            504
        )

    except Exception as error:

        if os.path.exists(output_path):

            try:
                os.remove(output_path)

            except OSError:
                pass

        app.logger.exception(
            "Video rendering failed."
        )

        return failure(
            "Video rendering failed: "
            + str(error),
            500
        )


# =====================================================
# SERVE GENERATED AUDIO
# =====================================================

@app.route(
    "/audio/<filename>",
    methods=["GET"]
)
def serve_audio(filename):

    if not re.fullmatch(
        r"[a-f0-9-]{36}\.mp3",
        filename
    ):

        return failure(
            "Invalid audio filename.",
            400
        )

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="audio/mpeg",
        conditional=True,
        max_age=3600
    )


# =====================================================
# SERVE GENERATED VIDEOS
# =====================================================

@app.route(
    "/videos/<filename>",
    methods=["GET"]
)
def serve_video(filename):

    if not re.fullmatch(
        r"[a-f0-9-]{36}\.mp4",
        filename
    ):

        return failure(
            "Invalid video filename.",
            400
        )

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="video/mp4",
        conditional=True,
        max_age=3600
    )


# =====================================================
# ERROR HANDLERS
# =====================================================

@app.errorhandler(413)
def file_too_large(error):

    return failure(
        "Request is too large.",
        413
    )


@app.errorhandler(404)
def not_found(error):

    return failure(
        "Endpoint not found.",
        404
    )


@app.errorhandler(405)
def method_not_allowed(error):

    return failure(
        "HTTP method not allowed.",
        405
    )


@app.errorhandler(500)
def internal_error(error):

    app.logger.exception(
        "Unexpected server error."
    )

    return failure(
        "Internal server error.",
        500
    )


# =====================================================
# START SERVER
# =====================================================

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )
