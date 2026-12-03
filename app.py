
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

# Optional Google TTS support
try:
    from gtts import gTTS
except ImportError:
    gTTS = None


app = Flask(__name__)

# ==========================================
# GRACEWAY VIDEO SERVER SETTINGS
# ==========================================

VIDEO_DIR = "/tmp/graceway-videos"
os.makedirs(VIDEO_DIR, exist_ok=True)

PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL",
    "https://graceway-video-server.onrender.com"
).rstrip("/")

# Default background video.
# A background_image supplied to /render takes priority.
BACKGROUND_URL = os.environ.get(
    "BACKGROUND_VIDEO_URL",
    "https://github.com/mediaelement/mediaelement-files/raw/master/big_buck_bunny.mp4"
).strip()

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

MAX_BACKGROUND_SIZE = 200 * 1024 * 1024
MAX_AUDIO_SIZE = 50 * 1024 * 1024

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
            "Missing required programs: " + ", ".join(missing)
        )


# ==========================================
# DOWNLOAD FILES
# ==========================================

def download_file(url, destination, max_size, label):

    if not url:
        raise ValueError(label + ": Download URL is missing.")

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
        with urllib.request.urlopen(req, timeout=90) as response:

            content_type = response.headers.get(
                "Content-Type", ""
            ).lower()

            if "text/html" in content_type:
                raise ValueError(
                    label +
                    ": The URL returned an HTML page instead of media. "
                    "Check the direct download link and sharing permissions."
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
            label, total, content_type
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
# MEDIA VALIDATION
# ==========================================

def validate_media_file(path, label):

    if not os.path.isfile(path):
        raise RuntimeError(label + ": File does not exist.")

    if os.path.getsize(path) < 100:
        raise RuntimeError(label + ": File is too small.")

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
        raise RuntimeError(label + ": No media streams found.")

    if label in ("BACKGROUND VIDEO", "BACKGROUND IMAGE"):
        if not any(
            stream.get("codec_type") == "video"
            for stream in streams
        ):
            raise RuntimeError(
                label + ": No visual stream was found."
            )

    if label == "NARRATION AUDIO":
        if not any(
            stream.get("codec_type") == "audio"
            for stream in streams
        ):
            raise RuntimeError(
                label + ": No audio stream was found."
            )

    app.logger.info("%s validation successful.", label)

    return media_info


# ==========================================
# IDENTIFY IMAGE OR VIDEO
# ==========================================

def is_background_image(media_info, filename):

    image_codecs = {
        "mjpeg",
        "png",
        "webp",
        "bmp",
        "tiff",
        "gif",
        "jpeg2000"
    }

    streams = media_info.get("streams", [])

    for stream in streams:
        if stream.get("codec_type") == "video":
            if stream.get("codec_name", "").lower() in image_codecs:
                return True

    extension = os.path.splitext(filename)[1].lower()

    return extension in (
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff"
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

    ffmpeg_available = shutil.which("ffmpeg") is not None
    ffprobe_available = shutil.which("ffprobe") is not None

    healthy = ffmpeg_available and ffprobe_available

    return jsonify({
        "status": "success" if healthy else "error",
        "message": (
            "Graceway Video Server is running."
            if healthy else "Required media programs are missing."
        ),
        "service": "Graceway FFmpeg Video Engine",
        "ffmpeg": ffmpeg_available,
        "ffprobe": ffprobe_available,
        "gtts_available": gTTS is not None
    }), 200 if healthy else 500


# ==========================================
# VIDEO RENDER ENGINE
# Supports background video OR image
# ==========================================

@app.route("/render", methods=["POST"])
def render():

    check_programs()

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

    # Optional image or video supplied by Apps Script
    background_url = str(
        data.get("background_image") or
        data.get("background_video") or
        BACKGROUND_URL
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

    if not audio_url.startswith("https://"):
        return jsonify({
            "status": "error",
            "message": "Audio URL must use HTTPS."
        }), 400

    if not background_url.startswith("https://"):
        return jsonify({
            "status": "error",
            "message": "Background URL must use HTTPS."
        }), 400

    video_id = str(uuid.uuid4())
    output_file = video_id + ".mp4"
    output_path = os.path.join(VIDEO_DIR, output_file)

    try:

        with tempfile.TemporaryDirectory() as temp_dir:

            background_file = os.path.join(
                temp_dir, "background_media"
            )

            audio_file = os.path.join(
                temp_dir, "narration.mp3"
            )

            title_file = os.path.join(
                temp_dir, "title.txt"
            )

            caption_file = os.path.join(
                temp_dir, "caption.txt"
            )

            # ----------------------------------
            # 1. DOWNLOAD BACKGROUND
            # ----------------------------------

            app.logger.info("Downloading background media...")

            download_file(
                background_url,
                background_file,
                MAX_BACKGROUND_SIZE,
                "BACKGROUND MEDIA"
            )

            background_info = validate_media_file(
                background_file,
                "BACKGROUND VIDEO"
            )

            image_background = is_background_image(
                background_info,
                background_url
            )

            app.logger.info(
                "Background type: %s",
                "IMAGE" if image_background else "VIDEO"
            )

            # ----------------------------------
            # 2. DOWNLOAD NARRATION
            # ----------------------------------

            app.logger.info("Downloading narration audio...")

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
            # 3. PREPARE TEXT
            # ----------------------------------

            with open(
                title_file, "w", encoding="utf-8"
            ) as file:
                file.write(
                    prepare_text(title, 20, 120)
                )

            with open(
                caption_file, "w", encoding="utf-8"
            ) as file:
                file.write(
                    prepare_text(caption, 30, 1200)
                )

            # ----------------------------------
            # 4. CHECK FONT
            # ----------------------------------

            if not os.path.isfile(FONT):
                raise RuntimeError(
                    "Graceway font file not found: " + FONT
                )

            # ----------------------------------
            # 5. VIDEO FILTER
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
            # 6. PREPARE BACKGROUND INPUT
            # ----------------------------------

            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y"
            ]

            if image_background:

                # Still image: keep it visible until narration ends
                command.extend([
                    "-loop", "1",
                    "-framerate", "30",
                    "-i", background_file
                ])

            else:

                # Video: repeat background until narration ends
                command.extend([
                    "-stream_loop", "-1",
                    "-i", background_file
                ])

            # ----------------------------------
            # 7. ADD NARRATION AND RENDER
            # ----------------------------------

            command.extend([
                "-i", audio_file,
                "-vf", video_filter,
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-r", "30",
                "-c:a", "aac",
                "-b:a", "192k",
                "-pix_fmt", "yuv420p",
                "-shortest",
                "-movflags", "+faststart",
                output_path
            ])

            app.logger.info(
                "Starting Graceway video rendering..."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600
            )

            if result.returncode != 0:

                useful_error = (
                    result.stderr.strip() or
                    result.stdout.strip() or
                    "Unknown FFmpeg error."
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
            # 8. VERIFY OUTPUT
            # ----------------------------------

            if not os.path.isfile(output_path):
                raise RuntimeError(
                    "FFmpeg did not create the output video."
                )

            video_size = os.path.getsize(output_path)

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

        # --------------------------------------
        # 9. RETURN VIDEO URL
        # --------------------------------------

        video_url = (
            PUBLIC_BASE_URL +
            "/videos/" +
            output_file
        )

        return jsonify({
            "status": "success",
            "message": "Graceway video generated successfully.",
            "video_url": video_url,
            "video_id": video_id,
            "filename": output_file,
            "size_bytes": video_size,
            "background_type": (
                "image" if image_background else "video"
            )
        }), 200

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

    file_path = os.path.join(VIDEO_DIR, filename)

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

        audio_url = (
            PUBLIC_BASE_URL +
            "/audio/" +
            audio_filename
        )

        return jsonify({
            "status": "success",
            "message": "Narration generated successfully.",
            "audio_url": audio_url,
            "filename": audio_filename
        }), 200

    except Exception as error:

        app.logger.exception("TTS GENERATION FAILED")

        return jsonify({
            "status": "error",
            "message": str(error)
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

    file_path = os.path.join(VIDEO_DIR, filename)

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
# LOCAL STARTUP
# ==========================================

if __name__ == "__main__":

    check_programs()

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
