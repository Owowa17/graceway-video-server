
import asyncio
import hmac
import json
import logging
import os
import re
import shutil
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
# VERSION 3.1.0
# =====================================================

app = Flask(__name__)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)

logger = logging.getLogger(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024


# =====================================================
# OPTIONAL TTS ENGINES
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
MAX_TTS_SEGMENT_CHARACTERS = 420
MAX_TTS_SEGMENTS = 40

MAX_CAPTION_CHARACTERS = 600

RENDER_TIMEOUT = 600
DOWNLOAD_TIMEOUT = 90
FILE_MAX_AGE_SECONDS = 3600

TTS_DEFAULT_VOICE = "en-NG-EzinneNeural"


# =====================================================
# NARRATION PROFILES
# =====================================================

TTS_PROFILES = {
    "devotional": {
        "rate": "-8%",
        "pitch": "+0Hz",
        "volume": "+0%",
        "sentence_pause_ms": 420,
        "paragraph_pause_ms": 900
    },

    "scripture": {
        "rate": "-12%",
        "pitch": "+0Hz",
        "volume": "+0%",
        "sentence_pause_ms": 500,
        "paragraph_pause_ms": 1100
    },

    "prayer": {
        "rate": "-7%",
        "pitch": "+1Hz",
        "volume": "+0%",
        "sentence_pause_ms": 450,
        "paragraph_pause_ms": 1000
    },

    "encouragement": {
        "rate": "-5%",
        "pitch": "+0Hz",
        "volume": "+0%",
        "sentence_pause_ms": 350,
        "paragraph_pause_ms": 750
    }
}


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

    if not hmac.compare_digest(supplied, API_TOKEN):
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

    except ValueError:
        address = None

    if address is not None and not address.is_global:
        raise ValueError(
            label + ": Private IP addresses are forbidden."
        )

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

    validate_download_url(url, label)

    opener = urllib.request.build_opener(
        SafeRedirectHandler()
    )

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GracewayVideoServer/3.1",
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
        info = json.loads(result.stdout)

    except Exception:
        raise RuntimeError(
            label + ": Invalid FFprobe response."
        )

    streams = info.get("streams", [])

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
        value = value.replace(old, new)

    return value


# =====================================================
# NATURAL NARRATION TEXT PROCESSING
# =====================================================

def split_long_sentence(sentence, max_chars):

    sentence = sentence.strip()

    if len(sentence) <= max_chars:
        return [sentence]

    words = sentence.split()
    chunks = []
    current = ""

    for word in words:

        candidate = (
            current + " " + word
        ).strip()

        if len(candidate) <= max_chars:
            current = candidate

        else:

            if current:
                chunks.append(current)

            current = word

    if current:
        chunks.append(current)

    return chunks


def split_narration(text):

    paragraphs = [
        p.strip()
        for p in re.split(r"\n\s*\n+", text)
        if p.strip()
    ]

    segments = []

    for paragraph_index, paragraph in enumerate(paragraphs):

        sentences = re.split(
            r"(?<=[.!?])\s+",
            paragraph
        )

        sentences = [
            s.strip()
            for s in sentences
            if s.strip()
        ]

        for sentence_index, sentence in enumerate(sentences):

            pieces = split_long_sentence(
                sentence,
                MAX_TTS_SEGMENT_CHARACTERS
            )

            for piece_index, piece in enumerate(pieces):

                is_last_piece = (
                    piece_index == len(pieces) - 1
                )

                is_last_sentence = (
                    sentence_index == len(sentences) - 1
                )

                is_last_paragraph = (
                    paragraph_index == len(paragraphs) - 1
                )

                if not is_last_piece:
                    pause_type = "short"

                elif is_last_sentence and not is_last_paragraph:
                    pause_type = "paragraph"

                elif not is_last_sentence:
                    pause_type = "sentence"

                else:
                    pause_type = "none"

                segments.append({
                    "text": piece,
                    "pause_type": pause_type
                })

    if len(segments) > MAX_TTS_SEGMENTS:
        raise ValueError(
            "Narration contains too many segments. "
            "Please shorten the text."
        )

    return segments


# =====================================================
# TTS AUDIO STITCHING
# =====================================================

def stitch_audio_segments(
    segment_files,
    segments,
    output_path,
    sentence_pause_ms,
    paragraph_pause_ms
):

    if not segment_files:
        raise RuntimeError(
            "No narration audio segments were generated."
        )

    if len(segment_files) == 1:
        shutil.copy2(
            segment_files[0],
            output_path
        )
        return

    if not executable_available("ffmpeg"):
        raise RuntimeError(
            "FFmpeg is required for natural audio stitching."
        )

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y"
    ]

    filter_parts = []
    ordered_labels = []
    input_index = 0
    label_index = 0

    def add_audio_input(index):

        nonlocal label_index

        label = "a" + str(label_index)

        filter_parts.append(
            f"[{index}:a:0]"
            "aresample=24000,"
            "aformat=sample_fmts=fltp:"
            "sample_rates=24000:"
            f"channel_layouts=mono[{label}]"
        )

        ordered_labels.append(
            "[" + label + "]"
        )

        label_index += 1

    for index, segment_file in enumerate(segment_files):

        command.extend([
            "-i",
            segment_file
        ])

        add_audio_input(input_index)
        input_index += 1

        pause_type = segments[index]["pause_type"]

        if pause_type == "none":
            continue

        if pause_type == "short":
            pause_ms = 150

        elif pause_type == "paragraph":
            pause_ms = paragraph_pause_ms

        else:
            pause_ms = sentence_pause_ms

        if pause_ms <= 0:
            continue

        pause_seconds = pause_ms / 1000.0

        command.extend([
            "-f", "lavfi",
            "-t", str(pause_seconds),
            "-i", "anullsrc=r=24000:cl=mono"
        ])

        add_audio_input(input_index)
        input_index += 1

    concat_inputs = "".join(ordered_labels)

    filter_parts.append(
        concat_inputs
        + f"concat=n={len(ordered_labels)}:v=0:a=1,"
        + "loudnorm=I=-16:TP=-1.5:LRA=11[out]"
    )

    command.extend([
        "-filter_complex",
        ";".join(filter_parts),
        "-map", "[out]",
        "-c:a", "libmp3lame",
        "-q:a", "3",
        "-ar", "24000",
        "-ac", "1",
        "-id3v2_version", "3",
        output_path
    ])

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=180
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Audio stitching failed: "
            + result.stderr[-3000:]
        )

    if (
        not os.path.isfile(output_path)
        or os.path.getsize(output_path) < 1000
    ):
        raise RuntimeError(
            "Stitched narration audio is empty."
        )


# =====================================================
# EDGE TTS SEGMENT GENERATION
# =====================================================

async def generate_edge_segments(
    segments,
    segment_directory,
    voice,
    rate,
    pitch,
    volume
):

    files = []

    for index, segment in enumerate(segments):

        segment_file = os.path.join(
            segment_directory,
            "edge_segment_"
            + str(index)
            + ".mp3"
        )

        communicate = edge_tts.Communicate(
            text=segment["text"],
            voice=voice,
            rate=rate,
            pitch=pitch,
            volume=volume
        )

        await communicate.save(segment_file)

        if (
            not os.path.isfile(segment_file)
            or os.path.getsize(segment_file) < 100
        ):
            raise RuntimeError(
                "Edge TTS returned an empty segment "
                + str(index + 1)
            )

        files.append(segment_file)

    return files


# =====================================================
# GOOGLE TTS SEGMENT GENERATION
# =====================================================

def generate_gtts_segments(
    segments,
    segment_directory
):

    files = []

    for index, segment in enumerate(segments):

        segment_file = os.path.join(
            segment_directory,
            "google_segment_"
            + str(index)
            + ".mp3"
        )

        tts = gtts_module(
            text=segment["text"],
            lang="en",
            slow=False
        )

        tts.save(segment_file)

        if (
            not os.path.isfile(segment_file)
            or os.path.getsize(segment_file) < 100
        ):
            raise RuntimeError(
                "Google TTS returned an empty segment "
                + str(index + 1)
            )

        files.append(segment_file)

    return files


# =====================================================
# HEALTH CHECK
# =====================================================

@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():

    ffmpeg_ok = executable_available("ffmpeg")
    ffprobe_ok = executable_available("ffprobe")

    return jsonify({

        "status": (
            "success"
            if ffmpeg_ok and ffprobe_ok
            else "degraded"
        ),

        "message": "Graceway Video Server",

        "version": "3.1.0",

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

        "natural_pacing_available": (
            ffmpeg_ok
        ),

        "voice_profiles": list(
            TTS_PROFILES.keys()
        ),

        "default_voice": TTS_DEFAULT_VOICE,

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

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    if edge_tts is None and gtts_module is None:
        return failure(
            "No TTS engine is installed.",
            503
        )

    cleanup_old_files()

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return failure(
            "A valid JSON body is required."
        )

    text = str(
        data.get("text") or ""
    ).strip()

    voice = str(
        data.get("voice") or TTS_DEFAULT_VOICE
    ).strip()

    if not text:
        return failure("Text is required.")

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
        return failure("Invalid voice name.")

    # -------------------------------------------------
    # Select narration profile
    # -------------------------------------------------

    profile = str(
        data.get("profile") or "devotional"
    ).strip().lower()

    if profile not in TTS_PROFILES:
        return failure(
            "Invalid narration profile. Available profiles: "
            + ", ".join(TTS_PROFILES.keys())
        )

    profile_settings = TTS_PROFILES[profile]

    rate = str(
        data.get("rate", profile_settings["rate"])
    ).strip()

    pitch = str(
        data.get("pitch", profile_settings["pitch"])
    ).strip()

    volume = str(
        data.get("volume", profile_settings["volume"])
    ).strip()

    if not re.fullmatch(r"[+-]\d{1,2}%", rate):
        return failure("Invalid speaking rate.")

    if not re.fullmatch(r"[+-]\d{1,3}Hz", pitch):
        return failure("Invalid voice pitch.")

    if not re.fullmatch(r"[+-]\d{1,2}%", volume):
        return failure("Invalid voice volume.")

    rate_value = int(rate[:-1])
    pitch_value = int(pitch[:-2])
    volume_value = int(volume[:-1])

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

    # -------------------------------------------------
    # Pause controls
    # -------------------------------------------------

    try:
        sentence_pause_ms = int(
            data.get(
                "sentence_pause_ms",
                profile_settings["sentence_pause_ms"]
            )
        )

        paragraph_pause_ms = int(
            data.get(
                "paragraph_pause_ms",
                profile_settings["paragraph_pause_ms"]
            )
        )

    except (TypeError, ValueError):
        return failure(
            "Pause values must be whole numbers."
        )

    if not 100 <= sentence_pause_ms <= 1500:
        return failure(
            "Sentence pause must be between 100 and 1500 milliseconds."
        )

    if not 100 <= paragraph_pause_ms <= 2500:
        return failure(
            "Paragraph pause must be between 100 and 2500 milliseconds."
        )

    # -------------------------------------------------
    # Split narration
    # -------------------------------------------------

    try:
        segments = split_narration(text)

    except ValueError as error:
        return failure(str(error))

    if not segments:
        return failure(
            "No usable narration segments were found."
        )

    # If FFmpeg is unavailable, preserve basic TTS
    # by synthesizing the complete text as one segment.
    pacing_enabled = executable_available("ffmpeg")

    if not pacing_enabled:
        app.logger.warning(
            "FFmpeg unavailable. Natural pacing disabled."
        )

        segments = [{
            "text": text,
            "pause_type": "none"
        }]

    # -------------------------------------------------
    # Create unique audio output
    # -------------------------------------------------

    audio_file = str(uuid.uuid4()) + ".mp3"

    audio_path = os.path.join(
        VIDEO_DIR,
        audio_file
    )

    engine_used = None
    errors = []

    # -------------------------------------------------
    # Generate Edge TTS audio
    # -------------------------------------------------

    if edge_tts is not None:

        try:
            with tempfile.TemporaryDirectory(
                dir=VIDEO_DIR
            ) as segment_directory:

                segment_files = asyncio.run(
                    generate_edge_segments(
                        segments,
                        segment_directory,
                        voice,
                        rate,
                        pitch,
                        volume
                    )
                )

                if pacing_enabled:

                    stitch_audio_segments(
                        segment_files,
                        segments,
                        audio_path,
                        sentence_pause_ms,
                        paragraph_pause_ms
                    )

                else:

                    shutil.copy2(
                        segment_files[0],
                        audio_path
                    )

                if (
                    not os.path.isfile(audio_path)
                    or os.path.getsize(audio_path) < 1000
                ):
                    raise RuntimeError(
                        "Edge TTS produced invalid final audio."
                    )

                engine_used = "edge-tts"

        except Exception as error:

            errors.append(
                "Edge-TTS: " + str(error)
            )

            app.logger.exception(
                "Edge TTS generation failed."
            )

            if os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except OSError:
                    pass

    # -------------------------------------------------
    # Google TTS fallback
    # -------------------------------------------------

    if engine_used is None and gtts_module is not None:

        try:
            with tempfile.TemporaryDirectory(
                dir=VIDEO_DIR
            ) as segment_directory:

                segment_files = generate_gtts_segments(
                    segments,
                    segment_directory
                )

                if pacing_enabled:

                    stitch_audio_segments(
                        segment_files,
                        segments,
                        audio_path,
                        sentence_pause_ms,
                        paragraph_pause_ms
                    )

                else:

                    shutil.copy2(
                        segment_files[0],
                        audio_path
                    )

                if (
                    not os.path.isfile(audio_path)
                    or os.path.getsize(audio_path) < 1000
                ):
                    raise RuntimeError(
                        "Google TTS produced invalid final audio."
                    )

                engine_used = "gtts"

        except Exception as error:

            errors.append(
                "gTTS: " + str(error)
            )

            app.logger.exception(
                "Google TTS fallback failed."
            )

            if os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except OSError:
                    pass

    # -------------------------------------------------
    # Final validation
    # -------------------------------------------------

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

    audio_url = (
        PUBLIC_BASE_URL
        + "/audio/"
        + audio_file
    )

    app.logger.info(
        "Graceway natural TTS generated. "
        "Engine=%s Profile=%s Voice=%s Segments=%s",
        engine_used,
        profile,
        voice,
        len(segments)
    )

    return success({

        "audio_url": audio_url,

        "audio_file": audio_file,

        "voice": voice,

        "engine": engine_used,

        "profile": profile,

        "rate": rate,

        "pitch": pitch,

        "volume": volume,

        "segments": len(segments),

        "sentence_pause_ms": sentence_pause_ms,

        "paragraph_pause_ms": paragraph_pause_ms,

        "natural_pacing": pacing_enabled

    })


# =====================================================
# LONG-FORM TTS - RELATIONSHIP SERIES
# =====================================================

def split_long_narration_requests(text, max_chars=2500):

    paragraphs = [
        p.strip()
        for p in re.split(r"\n\s*\n+", text)
        if p.strip()
    ]

    chunks = []

    for paragraph in paragraphs:

        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", paragraph)
            if s.strip()
        ]

        current = ""

        for sentence in sentences:

            pieces = split_long_sentence(
                sentence,
                max_chars
            )

            for piece in pieces:

                candidate = (
                    current + " " + piece
                ).strip()

                if len(candidate) <= max_chars:
                    current = candidate

                else:

                    if current:
                        chunks.append({
                            "text": current,
                            "pause_type": "sentence"
                        })

                    current = piece

        if current:
            chunks.append({
                "text": current,
                "pause_type": "paragraph"
            })

    if chunks:
        chunks[-1]["pause_type"] = "none"

    return chunks


@app.route("/tts/long", methods=["POST"])
def generate_long_tts():

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    if edge_tts is None and gtts_module is None:
        return failure(
            "No TTS engine is installed.",
            503
        )

    if not executable_available("ffmpeg"):
        return failure(
            "FFmpeg is required for long-form audio.",
            503
        )

    if not executable_available("ffprobe"):
        return failure(
            "FFprobe is required for long-form audio.",
            503
        )

    cleanup_old_files()

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return failure(
            "A valid JSON body is required."
        )

    narration = str(
        data.get("text") or ""
    ).strip()

    voice = str(
        data.get("voice") or TTS_DEFAULT_VOICE
    ).strip()

    profile = str(
        data.get("profile") or "devotional"
    ).strip().lower()

    if not narration:
        return failure(
            "Narration text is required."
        )

    if len(narration) > 30000:
        return failure(
            "Long-form narration exceeds 30000 characters."
        )

    if profile not in TTS_PROFILES:
        return failure(
            "Invalid narration profile. Available profiles: "
            + ", ".join(TTS_PROFILES.keys())
        )

    if (
        len(voice) > 100
        or not re.fullmatch(r"[A-Za-z0-9_-]+", voice)
    ):
        return failure("Invalid voice name.")

    chunks = split_long_narration_requests(
        narration
    )

    if not chunks:
        return failure(
            "No narration sections were found."
        )

    if len(chunks) > 20:
        return failure(
            "Narration contains too many sections."
        )

    profile_settings = TTS_PROFILES[profile]

    try:

        sentence_pause_ms = int(
            data.get(
                "sentence_pause_ms",
                profile_settings["sentence_pause_ms"]
            )
        )

        paragraph_pause_ms = int(
            data.get(
                "paragraph_pause_ms",
                profile_settings["paragraph_pause_ms"]
            )
        )

    except (TypeError, ValueError):

        return failure(
            "Pause values must be whole numbers."
        )

    if not 100 <= sentence_pause_ms <= 1500:
        return failure(
            "Invalid sentence pause."
        )

    if not 100 <= paragraph_pause_ms <= 2500:
        return failure(
            "Invalid paragraph pause."
        )

    generated_files = []
    output_path = None

    try:

        # Generate each section through the existing
        # /tts endpoint. The existing TTS engine remains
        # unchanged.

        with app.test_client() as client:

            for index, chunk in enumerate(chunks):

                response = client.post(
                    "/tts",
                    json={
                        "text": chunk["text"],
                        "voice": voice,
                        "profile": profile
                    },
                    headers={
                        "X-App-Token": API_TOKEN
                    }
                )

                result = response.get_json(
                    silent=True
                )

                if (
                    response.status_code != 200
                    or not isinstance(result, dict)
                    or result.get("status") != "success"
                ):

                    message = (
                        result.get(
                            "message",
                            "Unknown TTS error"
                        )
                        if isinstance(result, dict)
                        else "Invalid TTS response"
                    )

                    raise RuntimeError(
                        "Section "
                        + str(index + 1)
                        + " failed: "
                        + message
                    )

                local_file = resolve_local_audio_url(
                    result.get("audio_url", "")
                )

                if not local_file:
                    raise RuntimeError(
                        "Could not locate generated audio "
                        "for section "
                        + str(index + 1)
                    )

                generated_files.append(local_file)

        # Create the final combined MP3.

        output_filename = (
            str(uuid.uuid4()) + ".mp3"
        )

        output_path = os.path.join(
            VIDEO_DIR,
            output_filename
        )

        stitch_audio_segments(
            generated_files,
            chunks,
            output_path,
            sentence_pause_ms,
            paragraph_pause_ms
        )

        validate_media_file(
            output_path,
            "NARRATION AUDIO"
        )

        audio_url = (
            PUBLIC_BASE_URL
            + "/audio/"
            + output_filename
        )

        app.logger.info(
            "Long-form TTS completed. "
            "Characters=%s Sections=%s Profile=%s",
            len(narration),
            len(chunks),
            profile
        )

        return success({
            "audio_url": audio_url,
            "audio_file": output_filename,
            "voice": voice,
            "profile": profile,
            "characters": len(narration),
            "sections": len(chunks),
            "natural_pacing": True
        })

    except Exception as error:

        app.logger.exception(
            "Long-form TTS generation failed."
        )

        if (
            output_path
            and os.path.isfile(output_path)
        ):
            try:
                os.remove(output_path)
            except OSError:
                pass

        return failure(
            "Long-form audio generation failed: "
            + str(error),
            500
        )

    finally:

        # Remove temporary section files.
        # Keep the final combined MP3.

        for temporary_file in generated_files:

            if os.path.isfile(temporary_file):

                try:
                    os.remove(temporary_file)
                except OSError:
                    pass


# =====================================================
# END LONG-FORM TTS
# =====================================================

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

    data = request.get_json(silent=True)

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

    video_id = str(uuid.uuid4())

    output_file = video_id + ".mp4"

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

            font_path = escape_filter_path(FONT)
            title_path = escape_filter_path(title_file)
            caption_path = escape_filter_path(caption_file)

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

                video_filter += "[bg]null[out]"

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
            try:
                os.remove(output_path)
            except OSError:
                pass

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
            "Video rendering failed: " + str(error),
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
