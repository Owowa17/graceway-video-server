
import asyncio
import hmac
import json
import logging
import os
import secrets
import subprocess
import tempfile
import textwrap
import uuid
import urllib.request
import urllib.error

from urllib.parse import urlparse
from ipaddress import ip_address

from flask import Flask, request, jsonify, send_from_directory


# ==========================================
# OPTIONAL EDGE TTS IMPORT
# ==========================================

try:
    import edge_tts
except ImportError:
    edge_tts = None


# ==========================================
# FLASK APPLICATION
# ==========================================

app = Flask(__name__)

logging.basicConfig(level=logging.INFO)

app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024


# ==========================================
# GRACEWAY VIDEO SERVER SETTINGS
# ==========================================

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


# ==========================================
# API AUTHENTICATION
# ==========================================

def authorized():
    """
    If GRACEWAY_API_TOKEN is configured on Render,
    protected endpoints require X-App-Token.

    If the environment variable is empty, authentication
    is disabled for backward compatibility.
    """

    if not API_TOKEN:
        return True

    supplied_token = request.headers.get("X-App-Token", "")

    return hmac.compare_digest(
        supplied_token,
        API_TOKEN
    )


def require_api_token():
    if not authorized():
        return jsonify({
            "status": "error",
            "message": "Unauthorized. Invalid or missing API token."
        }), 401

    return None


# ==========================================
# DOWNLOAD URL VALIDATION
# ==========================================

def validate_download_url(url, label):
    if not url:
        raise ValueError(label + ": Download URL is missing.")

    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise ValueError(
            label + ": Only HTTPS download URLs are allowed."
        )

    if not parsed.hostname:
        raise ValueError(label + ": Invalid download hostname.")

    if parsed.username or parsed.password:
        raise ValueError(
            label + ": URLs containing credentials are not allowed."
        )

    hostname = parsed.hostname.lower()

    if hostname in ("localhost",):
        raise ValueError(
            label + ": Localhost URLs are not allowed."
        )

    try:
        address = ip_address(hostname)

        if not address.is_global:
            raise ValueError(
                label + ": Private or non-public IP addresses are not allowed."
            )

    except ValueError as error:
        if "not allowed" in str(error):
            raise

    return parsed


# ==========================================
# DOWNLOAD FILES
# ==========================================

def download_file(url, destination, max_size, label):

    validate_download_url(url, label)

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GracewayVideoServer/1.0",
            "Accept": "*/*"
        }
    )

    total = 0

    try:
        with urllib.request.urlopen(
            req,
            timeout=90
        ) as response:

            content_type = response.headers.get(
                "Content-Type",
                ""
            ).lower()

            if "text/html" in content_type:
                raise ValueError(
                    label + ": URL returned HTML instead of a media file."
                )

            content_length = response.headers.get("Content-Length")

            if content_length:
                try:
                    if int(content_length) > max_size:
                        raise ValueError(
                            label + ": Download exceeds size limit."
                        )
                except ValueError as error:
                    if "exceeds size limit" in str(error):
                        raise

            with open(destination, "wb") as output:

                while True:

                    chunk = response.read(1024 * 1024)

                    if not chunk:
                        break

                    total += len(chunk)

                    if total > max_size:
                        raise ValueError(
                            label + ": Download exceeds size limit."
                        )

                    output.write(chunk)

        if total == 0:
            raise RuntimeError(
                label + ": Downloaded file is empty."
            )

        app.logger.info(
            "%s downloaded successfully: %s bytes; Content-Type: %s",
            label,
            total,
            content_type
        )

    except urllib.error.HTTPError as error:

        raise RuntimeError(
            label + " download failed. HTTP "
            + str(error.code) + ": " + str(error.reason)
        )

    except urllib.error.URLError as error:

        raise RuntimeError(
            label + " connection failed: " + str(error.reason)
        )

    return total


# ==========================================
# MEDIA VALIDATION
# ==========================================

def validate_media_file(path, label):

    if not os.path.exists(path):
        raise RuntimeError(
            label + ": File does not exist."
        )

    if os.path.getsize(path) < 100:
        raise RuntimeError(
            label + ": File is too small or empty."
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
            label + " is not a valid media file:\n"
            + result.stderr[-2000:]
        )

    try:
        media_info = json.loads(result.stdout)

    except Exception:
        raise RuntimeError(
            label + ": FFprobe returned invalid information."
        )

    streams = media_info.get("streams", [])

    if not streams:
        raise RuntimeError(
            label + ": No media streams found."
        )

    if label == "BACKGROUND VIDEO":
        if not any(
            stream.get("codec_type") == "video"
            for stream in streams
        ):
            raise RuntimeError(
                "BACKGROUND VIDEO contains no video stream."
            )

    if label == "NARRATION AUDIO":
        if not any(
            stream.get("codec_type") == "audio"
            for stream in streams
        ):
            raise RuntimeError(
                "NARRATION AUDIO contains no audio stream."
            )

    if label == "GENERATED VIDEO":
        if not any(
            stream.get("codec_type") == "video"
            for stream in streams
        ):
            raise RuntimeError(
                "GENERATED VIDEO contains no video stream."
            )

    app.logger.info("%s validation successful.", label)

    return media_info


# ==========================================
# TEXT PREPARATION
# ==========================================

def prepare_text(value, width, limit):

    value = str(value or "").strip()

    value = value[:limit]

    return "\n".join(
        textwrap.wrap(
            value,
            width=width,
            break_long_words=True,
            break_on_hyphens=True
        )
    )


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():

    return jsonify({
        "status": "success",
        "message": "Graceway Video Server is running.",
        "tts_available": edge_tts is not None,
        "ffmpeg_available": (
            subprocess.run(
                ["ffmpeg", "-version"],
                capture_output=True
            ).returncode == 0
        )
    }), 200


# ==========================================
# VIDEO RENDER ENGINE
# ==========================================

@app.route("/render", methods=["POST"])
def render():

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    data = request.get_json(silent=True) or {}

    title = str(
        data.get("title") or "Daily Grace"
    ).strip()

    caption = str(
        data.get("text") or ""
    ).strip()

    audio_url = str(
        data.get("audio_url") or ""
    ).strip()

    if not caption or not audio_url:

        return jsonify({
            "status": "error",
            "message": "Missing caption or audio URL."
        }), 400

    title = title[:120]
    caption = caption[:1200]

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

            audio_file = os.path.join(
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

            # 1. DOWNLOAD BACKGROUND VIDEO

            app.logger.info(
                "Downloading background video..."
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

            # 2. DOWNLOAD NARRATION AUDIO

            app.logger.info(
                "Downloading narration audio..."
            )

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

            # 3. DOWNLOAD LOGO

            has_logo = False

            if LOGO_URL:

                try:

                    app.logger.info(
                        "Downloading Graceway logo..."
                    )

                    download_file(
                        LOGO_URL,
                        logo_file,
                        MAX_LOGO_SIZE,
                        "LOGO"
                    )

                    has_logo = (
                        os.path.exists(logo_file)
                        and os.path.getsize(logo_file) > 0
                    )

                except Exception as error:

                    app.logger.warning(
                        "Logo download failed: %s. Rendering without logo.",
                        error
                    )

            # 4. PREPARE OVERLAY TEXT

            with open(
                title_file,
                "w",
                encoding="utf-8"
            ) as file:

                file.write(
                    prepare_text(title, 20, 120)
                )

            with open(
                caption_file,
                "w",
                encoding="utf-8"
            ) as file:

                file.write(
                    prepare_text(caption, 30, 1200)
                )

            if not os.path.exists(FONT):
                raise RuntimeError(
                    "Graceway font file not found: " + FONT
                )

            # 5. PREPARE FFMPEG FILTERS

            video_filter = (
                "[0:v]"
                "scale=720:1280:force_original_aspect_ratio=increase,"
                "crop=720:1280,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={title_file}:"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=48:"
                "x=(w-text_w)/2:"
                "y=200:"
                "box=1:"
                "boxcolor=black@0.55:"
                "boxborderw=20,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={caption_file}:"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=26:"
                "x=(w-text_w)/2:"
                "y=h-text_h-180:"
                "box=1:"
                "boxcolor=black@0.45:"
                "boxborderw=15[bg];"
            )

            if has_logo:

                video_filter += (
                    "[1:v]scale=70:-1[logo];"
                    "[bg][logo]"
                    "overlay=W-w-20:20[out]"
                )

                audio_input_index = "2:a:0"

            else:

                video_filter += "[bg]null[out]"

                audio_input_index = "1:a:0"

            # 6. BUILD FFMPEG COMMAND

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
                    "-i", logo_file
                ])

            command.extend([
                "-i", audio_file,

                "-filter_complex",
                video_filter,

                "-map", "[out]",
                "-map", audio_input_index,

                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "28",
                "-threads", "1",

                "-c:a", "aac",
                "-b:a", "128k",

                "-pix_fmt", "yuv420p",

                "-shortest",
                "-movflags", "+faststart",

                output_path
            ])

            # 7. RENDER VIDEO

            app.logger.info(
                "Starting Graceway FFmpeg rendering..."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600
            )

            if result.returncode != 0:

                raise RuntimeError(
                    "FFmpeg rendering failed:\n"
                    + result.stderr[-5000:]
                )

            if (
                not os.path.exists(output_path)
                or os.path.getsize(output_path) == 0
            ):

                raise RuntimeError(
                    "Generated video is empty."
                )

            validate_media_file(
                output_path,
                "GENERATED VIDEO"
            )

            app.logger.info(
                "GRACEWAY VIDEO RENDER SUCCESSFUL."
            )

        video_url = (
            PUBLIC_BASE_URL
            + "/videos/"
            + output_file
        )

        return jsonify({
            "status": "success",
            "video_url": video_url,
            "video_id": video_id
        }), 200

    except Exception as error:

        if os.path.exists(output_path):

            try:
                os.remove(output_path)

            except OSError:
                pass

        app.logger.exception(
            "GRACEWAY VIDEO RENDER FAILED"
        )

        return jsonify({
            "status": "error",
            "message": str(error)
        }), 500


# ==========================================
# EDGE TTS GENERATION ENGINE
# ==========================================

@app.route("/tts", methods=["POST"])
def generate_tts():

    auth_error = require_api_token()

    if auth_error:
        return auth_error

    data = request.get_json(silent=True) or {}

    text = str(
        data.get("text") or ""
    ).strip()

    voice = str(
        data.get("voice") or "en-NG-EzinneNeural"
    ).strip()

    if not text:

        return jsonify({
            "status": "error",
            "message": "Text is required."
        }), 400

    if edge_tts is None:

        return jsonify({
            "status": "error",
            "message": "edge-tts is not installed on this server."
        }), 500

    if len(text) > MAX_TTS_CHARACTERS:

        return jsonify({
            "status": "error",
            "message": (
                "Text is too long. Maximum "
                + str(MAX_TTS_CHARACTERS)
                + " characters."
            )
        }), 400

    # Basic input validation for the voice name.

    if (
        len(voice) > 100
        or not voice.replace("-", "").replace("_", "").isalnum()
    ):

        return jsonify({
            "status": "error",
            "message": "Invalid voice name."
        }), 400

    audio_file = str(uuid.uuid4()) + ".mp3"

    audio_path = os.path.join(
        VIDEO_DIR,
        audio_file
    )

    try:

        async def create_audio():

            communicate = edge_tts.Communicate(
                text,
                voice
            )

            await communicate.save(audio_path)

        # Flask handles this request synchronously.
        asyncio.run(create_audio())

        if (
            not os.path.exists(audio_path)
            or os.path.getsize(audio_path) < 1000
        ):

            raise RuntimeError(
                "The voice service returned no usable audio."
            )

        audio_url = (
            PUBLIC_BASE_URL
            + "/audio/"
            + audio_file
        )

        app.logger.info(
            "GRACEWAY TTS SUCCESSFUL: %s",
            audio_file
        )

        return jsonify({
            "status": "success",
            "audio_url": audio_url,
            "audio_file": audio_file,
            "voice": voice
        }), 200

    except Exception as error:

        if os.path.exists(audio_path):

            try:
                os.remove(audio_path)

            except OSError:
                pass

        app.logger.exception(
            "GRACEWAY TTS GENERATION FAILED"
        )

        return jsonify({
            "status": "error",
            "message": str(error)
        }), 500


# ==========================================
# SERVE GENERATED AUDIO
# ==========================================

@app.route("/audio/<filename>", methods=["GET"])
def serve_audio(filename):

    if (
        os.path.basename(filename) != filename
        or not filename.lower().endswith(".mp3")
    ):

        return jsonify({
            "status": "error",
            "message": "Invalid audio filename."
        }), 400

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="audio/mpeg",
        conditional=True
    )


# ==========================================
# SERVE GENERATED VIDEOS
# ==========================================

@app.route("/videos/<filename>", methods=["GET"])
def serve_video(filename):

    if (
        os.path.basename(filename) != filename
        or not filename.lower().endswith(".mp4")
    ):

        return jsonify({
            "status": "error",
            "message": "Invalid video filename."
        }), 400

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="video/mp4",
        conditional=True
    )


# ==========================================
# START SERVER
# ==========================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
