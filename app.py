
from flask import Flask, request, jsonify, send_from_directory
import subprocess
import urllib.request
import urllib.error
import uuid
import os
import tempfile
import textwrap
import traceback
import json
import shutil
from urllib.parse import urlparse

# ==========================================
# OPTIONAL GOOGLE TTS SUPPORT
# ==========================================

try:
    from gtts import gTTS
except ImportError:
    gTTS = None


app = Flask(__name__)

# ==========================================
# GRACEWAY VIDEO SERVER SETTINGS
# ==========================================

APP_DIR = os.path.dirname(os.path.abspath(__file__))

VIDEO_DIR = "/tmp/graceway-videos"
os.makedirs(VIDEO_DIR, exist_ok=True)

# IMPORTANT:
# Background video is stored in the MAIN repository folder.
# It is NOT inside the assets folder.

BACKGROUND_FILE = os.path.join(
    APP_DIR,
    "background.mp4"
)

PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL",
    "https://graceway-video-server.onrender.com"
).rstrip("/")

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

MAX_AUDIO_SIZE = 50 * 1024 * 1024

DOWNLOAD_TIMEOUT = 90
RENDER_TIMEOUT = 600


# ==========================================
# CHECK REQUIRED PROGRAMS
# ==========================================

def check_programs():

    missing = []

    for program in ("ffmpeg", "ffprobe"):

        if not shutil.which(program):
            missing.append(program)

    if missing:

        raise RuntimeError(
            "Missing required programs: " +
            ", ".join(missing)
        )

    return True


# ==========================================
# CHECK BACKGROUND VIDEO
# ==========================================

def check_background_file():

    if not os.path.isfile(BACKGROUND_FILE):

        raise RuntimeError(
            "Background video is missing. "
            "Upload background.mp4 to the main "
            "GitHub repository folder and redeploy Render."
        )

    size = os.path.getsize(BACKGROUND_FILE)

    if size < 100:

        raise RuntimeError(
            "Background video exists but is too small. "
            "Current size: " + str(size) + " bytes."
        )

    return True


# ==========================================
# MEDIA VALIDATION
# ==========================================

def validate_media_file(path, label):

    if not os.path.isfile(path):

        raise RuntimeError(
            label + ": File does not exist."
        )

    if os.path.getsize(path) < 100:

        raise RuntimeError(
            label + ": File is too small."
        )

    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries",
            "format=format_name,duration",
            "-show_entries",
            "stream=codec_type,codec_name,width,height",
            "-of", "json",
            path
        ],
        capture_output=True,
        text=True,
        timeout=60
    )

    if result.returncode != 0:

        raise RuntimeError(
            label + " is not valid media:\n" +
            result.stderr[-3000:]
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

    has_video = any(
        stream.get("codec_type") == "video"
        for stream in streams
    )

    has_audio = any(
        stream.get("codec_type") == "audio"
        for stream in streams
    )

    if label in (
        "BACKGROUND VIDEO",
        "GENERATED VIDEO"
    ) and not has_video:

        raise RuntimeError(
            label + ": No video stream was found."
        )

    if label in (
        "NARRATION AUDIO",
        "GENERATED VIDEO"
    ) and not has_audio:

        raise RuntimeError(
            label + ": No audio stream was found."
        )

    app.logger.info(
        "%s validation successful.",
        label
    )

    return media_info


# ==========================================
# DOWNLOAD NARRATION AUDIO
# ==========================================

def download_file(url, destination, max_size, label):

    if not url:

        raise ValueError(
            label + ": Download URL is missing."
        )

    parsed = urlparse(url)

    if parsed.scheme != "https" or not parsed.hostname:

        raise ValueError(
            label + ": A valid HTTPS URL is required."
        )

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 GracewayVideoEngine/1.0"
        }
    )

    total = 0

    try:

        with urllib.request.urlopen(
            req,
            timeout=DOWNLOAD_TIMEOUT
        ) as response:

            content_type = response.headers.get(
                "Content-Type", ""
            ).lower()

            content_length = response.headers.get(
                "Content-Length"
            )

            if content_length:

                try:

                    if int(content_length) > max_size:

                        raise ValueError(
                            label + ": Download exceeds the size limit."
                        )

                except ValueError as error:

                    if "exceeds the size limit" in str(error):
                        raise

            if "text/html" in content_type:

                raise ValueError(
                    label +
                    ": The URL returned an HTML page instead of media."
                )

            with open(destination, "wb") as output:

                while True:

                    chunk = response.read(1024 * 1024)

                    if not chunk:
                        break

                    total += len(chunk)

                    if total > max_size:

                        raise ValueError(
                            label + ": Download exceeds the size limit."
                        )

                    output.write(chunk)

        if total < 100:

            raise ValueError(
                label + ": Downloaded file is empty or too small."
            )

        app.logger.info(
            "%s downloaded: %s bytes; Content-Type: %s",
            label,
            total,
            content_type
        )

        return {
            "size": total,
            "content_type": content_type
        }

    except urllib.error.HTTPError as error:

        raise RuntimeError(
            label + " download failed. HTTP " +
            str(error.code) + ": " + str(error.reason)
        )

    except urllib.error.URLError as error:

        raise RuntimeError(
            label + " connection failed: " + str(error.reason)
        )


# ==========================================
# TEXT PREPARATION
# ==========================================

def prepare_text(value, width, limit):

    value = str(value or "").strip()
    value = value[:limit]

    paragraphs = value.splitlines()

    wrapped = []

    for paragraph in paragraphs:

        if not paragraph.strip():

            wrapped.append("")
            continue

        wrapped.extend(
            textwrap.wrap(
                paragraph,
                width=width,
                break_long_words=True,
                break_on_hyphens=True
            )
        )

    return "\n".join(wrapped)


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():

    ffmpeg_available = (
        shutil.which("ffmpeg") is not None
    )

    ffprobe_available = (
        shutil.which("ffprobe") is not None
    )

    background_available = os.path.isfile(
        BACKGROUND_FILE
    )

    background_size = (
        os.path.getsize(BACKGROUND_FILE)
        if background_available else 0
    )

    background_valid = False
    background_error = None

    if background_available and background_size >= 100:

        try:

            validate_media_file(
                BACKGROUND_FILE,
                "BACKGROUND VIDEO"
            )

            background_valid = True

        except Exception as error:

            background_error = str(error)

    healthy = (
        ffmpeg_available
        and ffprobe_available
        and background_valid
    )

    response = {

        "status": "success" if healthy else "error",

        "message": (
            "Graceway Video Server is ready."
            if healthy else
            "Check FFmpeg, FFprobe, and root-level background.mp4."
        ),

        "service": "Graceway FFmpeg Video Engine",

        "ffmpeg": ffmpeg_available,

        "ffprobe": ffprobe_available,

        "background_video": background_valid,

        "background_size_bytes": background_size,

        "background_path": BACKGROUND_FILE,

        "gtts_available": gTTS is not None

    }

    if background_error:
        response["background_error"] = background_error

    return jsonify(response), 200 if healthy else 500


# ==========================================
# VIDEO RENDER ENGINE
# ==========================================

@app.route("/render", methods=["POST"])
def render():

    video_id = str(uuid.uuid4())

    output_file = video_id + ".mp4"

    output_path = os.path.join(
        VIDEO_DIR,
        output_file
    )

    try:

        # ----------------------------------
        # 1. CHECK SERVER REQUIREMENTS
        # ----------------------------------

        check_programs()
        check_background_file()

        validate_media_file(
            BACKGROUND_FILE,
            "BACKGROUND VIDEO"
        )

        if not os.path.isfile(FONT):

            raise RuntimeError(
                "Graceway font file not found: " + FONT
            )

        # ----------------------------------
        # 2. READ REQUEST
        # ----------------------------------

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

        if not caption:

            return jsonify({
                "status": "error",
                "message": "Video caption is missing."
            }), 400

        if not audio_url:

            return jsonify({
                "status": "error",
                "message": "Narration audio URL is missing."
            }), 400

        parsed_audio_url = urlparse(audio_url)

        if (
            parsed_audio_url.scheme != "https"
            or not parsed_audio_url.hostname
        ):

            return jsonify({
                "status": "error",
                "message": "Audio URL must be a valid HTTPS URL."
            }), 400

        # ----------------------------------
        # 3. PREPARE TEMPORARY FILES
        # ----------------------------------

        with tempfile.TemporaryDirectory() as temp_dir:

            audio_file = os.path.join(
                temp_dir,
                "narration.mp3"
            )

            title_file = os.path.join(
                temp_dir,
                "title.txt"
            )

            caption_file = os.path.join(
                temp_dir,
                "caption.txt"
            )

            # ----------------------------------
            # 4. LOAD ROOT-LEVEL BACKGROUND
            # ----------------------------------

            background_file = BACKGROUND_FILE

            app.logger.info(
                "Loading background: %s (%s bytes)",
                background_file,
                os.path.getsize(background_file)
            )

            # ----------------------------------
            # 5. DOWNLOAD NARRATION AUDIO
            # ----------------------------------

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

            # ----------------------------------
            # 6. PREPARE TITLE AND CAPTION
            # ----------------------------------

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

            # ----------------------------------
            # 7. VIDEO FILTER
            # ----------------------------------

            video_filter = (
                "scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={title_file}:"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=72:"
                "x=(w-text_w)/2:"
                "y=180:"
                "box=1:"
                "boxcolor=black@0.55:"
                "boxborderw=25,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={caption_file}:"
                "expansion=none:"
                "fontcolor=white:"
                "fontsize=38:"
                "x=(w-text_w)/2:"
                "y=h-text_h-250:"
                "box=1:"
                "boxcolor=black@0.45:"
                "boxborderw=20"
            )

            # ----------------------------------
            # 8. FFMPEG COMMAND
            # ----------------------------------

            command = [

                "ffmpeg",

                "-hide_banner",
                "-loglevel", "error",
                "-y",

                # Loop background video
                "-stream_loop", "-1",
                "-i", background_file,

                # Narration audio
                "-i", audio_file,

                # Text overlays
                "-vf", video_filter,

                # Map streams
                "-map", "0:v:0",
                "-map", "1:a:0",

                # Video encoding
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-r", "30",

                # Audio encoding
                "-c:a", "aac",
                "-b:a", "192k",

                # Compatibility
                "-pix_fmt", "yuv420p",

                # Stop when narration ends
                "-shortest",

                # Streaming optimization
                "-movflags", "+faststart",

                output_path
            ]

            # ----------------------------------
            # 9. RENDER VIDEO
            # ----------------------------------

            app.logger.info(
                "Starting Graceway video rendering..."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=RENDER_TIMEOUT
            )

            if result.returncode != 0:

                useful_error = (
                    result.stderr.strip()
                    or result.stdout.strip()
                    or "Unknown FFmpeg error."
                )

                app.logger.error(
                    "FFMPEG FAILURE:\n%s",
                    useful_error[-5000:]
                )

                raise RuntimeError(
                    "FFmpeg failed:\n" +
                    useful_error[-5000:]
                )

            # ----------------------------------
            # 10. VERIFY GENERATED VIDEO
            # ----------------------------------

            if not os.path.isfile(output_path):

                raise RuntimeError(
                    "FFmpeg did not create the output video."
                )

            video_size = os.path.getsize(
                output_path
            )

            if video_size < 1000:

                raise RuntimeError(
                    "Generated video is empty or too small."
                )

            validate_media_file(
                output_path,
                "GENERATED VIDEO"
            )

            app.logger.info(
                "VIDEO SUCCESS. Size: %s bytes",
                video_size
            )

        # ----------------------------------
        # 11. RETURN VIDEO URL
        # ----------------------------------

        video_url = (
            PUBLIC_BASE_URL +
            "/videos/" +
            output_file
        )

        return jsonify({

            "status": "success",

            "message": (
                "Graceway video generated successfully."
            ),

            "video_url": video_url,

            "video_id": video_id,

            "filename": output_file,

            "size_bytes": video_size,

            "background_type": "local_video"

        }), 200

    except subprocess.TimeoutExpired:

        if os.path.exists(output_path):
            os.remove(output_path)

        app.logger.exception(
            "GRACEWAY VIDEO RENDER TIMED OUT"
        )

        return jsonify({

            "status": "error",

            "message": "Video rendering timed out."

        }), 500

    except Exception as error:

        if os.path.exists(output_path):

            try:

                os.remove(output_path)

            except OSError:

                app.logger.exception(
                    "Could not remove failed video."
                )

        app.logger.exception(
            "GRACEWAY VIDEO RENDER FAILED"
        )

        return jsonify({

            "status": "error",

            "message": str(error),

            "details": traceback.format_exc()[-5000:]

        }), 500


# ==========================================
# SERVE GENERATED VIDEOS
# ==========================================

@app.route("/videos/<filename>", methods=["GET"])
def serve_video(filename):

    if os.path.basename(filename) != filename:

        return jsonify({
            "status": "error",
            "message": "Invalid filename."
        }), 400

    if not filename.lower().endswith(".mp4"):

        return jsonify({
            "status": "error",
            "message": "Invalid video format."
        }), 400

    file_path = os.path.join(
        VIDEO_DIR,
        filename
    )

    if not os.path.isfile(file_path):

        return jsonify({
            "status": "error",
            "message": "Video not found."
        }), 404

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="video/mp4",
        as_attachment=False,
        conditional=True
    )


# ==========================================
# OPTIONAL GOOGLE TTS ENGINE
# ==========================================

@app.route("/tts", methods=["POST"])
def generate_tts():

    data = request.get_json(silent=True) or {}

    narration_text = str(
        data.get("text") or ""
    ).strip()

    if not narration_text:

        return jsonify({

            "status": "error",

            "message": "Text is required."

        }), 400

    if gTTS is None:

        return jsonify({

            "status": "error",

            "message": "gTTS is not installed on this server."

        }), 500

    audio_id = str(uuid.uuid4())

    audio_filename = audio_id + ".mp3"

    audio_path = os.path.join(
        VIDEO_DIR,
        audio_filename
    )

    try:

        tts = gTTS(
            text=narration_text,
            lang="en",
            slow=False
        )

        tts.save(audio_path)

        if not os.path.isfile(audio_path):

            raise RuntimeError(
                "TTS audio file was not created."
            )

        audio_size = os.path.getsize(audio_path)

        if audio_size < 100:

            raise RuntimeError(
                "Generated TTS audio is empty."
            )

        audio_url = (
            PUBLIC_BASE_URL +
            "/audio/" +
            audio_filename
        )

        return jsonify({

            "status": "success",

            "message": (
                "Narration generated successfully."
            ),

            "audio_url": audio_url,

            "audio_id": audio_id,

            "filename": audio_filename,

            "size_bytes": audio_size

        }), 200

    except Exception as error:

        if os.path.exists(audio_path):

            try:
                os.remove(audio_path)
            except OSError:
                pass

        app.logger.exception(
            "GRACEWAY TTS FAILED"
        )

        return jsonify({

            "status": "error",

            "message": str(error),

            "details": traceback.format_exc()[-3000:]

        }), 500


# ==========================================
# SERVE GENERATED AUDIO
# ==========================================

@app.route("/audio/<filename>", methods=["GET"])
def serve_audio(filename):

    if os.path.basename(filename) != filename:

        return jsonify({

            "status": "error",

            "message": "Invalid filename."

        }), 400

    if not filename.lower().endswith(".mp3"):

        return jsonify({

            "status": "error",

            "message": "Invalid audio format."

        }), 400

    file_path = os.path.join(
        VIDEO_DIR,
        filename
    )

    if not os.path.isfile(file_path):

        return jsonify({

            "status": "error",

            "message": "Audio not found."

        }), 404

    return send_from_directory(
        VIDEO_DIR,
        filename,
        mimetype="audio/mpeg",
        as_attachment=False,
        conditional=True
    )


# ==========================================
# START SERVER
# ==========================================

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port
    )
