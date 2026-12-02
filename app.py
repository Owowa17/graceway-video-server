from flask import Flask, request, jsonify, send_from_directory
import subprocess
import urllib.request
import urllib.error
import uuid
import os
import tempfile
import textwrap
import traceback
from urllib.parse import urlparse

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

BACKGROUND_URL = os.environ.get(
    "BACKGROUND_VIDEO_URL",
    "https://drive.google.com/uc?export=download&id=15hjo1NJ2i5lz2fW6s3iZ2eDabfdlEOn7"
).strip()

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

MAX_BACKGROUND_SIZE = 200 * 1024 * 1024
MAX_AUDIO_SIZE = 50 * 1024 * 1024

# ==========================================
# DOWNLOAD FILES
# ==========================================

def download_file(url, destination, max_size, label):

    if not url or not str(url).startswith("https://"):
        raise ValueError(
            label + ": A valid HTTPS download URL is required."
        )

    parsed = urlparse(url)

    if not parsed.hostname:
        raise ValueError(label + ": Invalid download hostname.")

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
            raise ValueError(label + ": Downloaded file is empty.")

        app.logger.info(
            "%s downloaded: %s bytes; Content-Type: %s",
            label,
            total,
            content_type
        )

    except urllib.error.HTTPError as error:
        raise RuntimeError(
            label + " download failed. HTTP " +
            str(error.code) + ": " + str(error.reason)
        )

    except urllib.error.URLError as error:
        raise RuntimeError(
            label + " download connection failed: " + str(error.reason)
        )

    return total


# ==========================================
# MEDIA VALIDATION
# ==========================================

def validate_media_file(path, label):

    if not os.path.exists(path):
        raise RuntimeError(label + ": File does not exist.")

    if os.path.getsize(path) < 100:
        raise RuntimeError(label + ": File is too small or empty.")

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
            label + " is not a valid media file:\n" +
            result.stderr[-2000:]
        )

    import json

    try:
        media_info = json.loads(result.stdout)
    except Exception:
        raise RuntimeError(
            label + ": FFprobe returned invalid information."
        )

    streams = media_info.get("streams", [])

    if not streams:
        raise RuntimeError(label + ": No media streams found.")

    if label == "BACKGROUND VIDEO":
        if not any(s.get("codec_type") == "video" for s in streams):
            raise RuntimeError(
                "BACKGROUND VIDEO contains no video stream."
            )

    if label == "NARRATION AUDIO":
        if not any(s.get("codec_type") == "audio" for s in streams):
            raise RuntimeError(
                "NARRATION AUDIO contains no audio stream."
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
        "service": "FFmpeg Video Engine",
        "ffmpeg": True,
        "ffprobe": True
    }), 200


# ==========================================
# VIDEO RENDER ENGINE
# ==========================================

@app.route("/render", methods=["POST"])
def render():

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
            "message": "Audio URL is missing."
        }), 400

    if not audio_url.startswith("https://"):
        return jsonify({
            "status": "error",
            "message": "Audio URL must use HTTPS."
        }), 400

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

            title_file = os.path.join(
                temp_dir,
                "title.txt"
            )

            caption_file = os.path.join(
                temp_dir,
                "caption.txt"
            )

            # ----------------------------------
            # DOWNLOAD BACKGROUND VIDEO
            # ----------------------------------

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

            # ----------------------------------
            # DOWNLOAD NARRATION AUDIO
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
            # PREPARE OVERLAY TEXT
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
            # CHECK FONT
            # ----------------------------------

            if not os.path.exists(FONT):
                raise RuntimeError(
                    "Graceway font file not found: " + FONT
                )

            # ----------------------------------
            # FFMPEG VIDEO FILTER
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
            # FFMPEG COMMAND
            # ----------------------------------

            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-stream_loop", "-1",
                "-i", background_file,
                "-i", audio_file,
                "-vf", video_filter,
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-c:a", "aac",
                "-b:a", "192k",
                "-pix_fmt", "yuv420p",
                "-shortest",
                "-movflags", "+faststart",
                output_path
            ]

            app.logger.info(
                "Starting Graceway FFmpeg rendering..."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600
            )

            # ----------------------------------
            # FFMPEG ERROR REPORTING
            # ----------------------------------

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
            # VERIFY GENERATED VIDEO
            # ----------------------------------

            if not os.path.exists(output_path):
                raise RuntimeError(
                    "FFmpeg did not create the video."
                )

            video_size = os.path.getsize(output_path)

            if video_size == 0:
                raise RuntimeError(
                    "Generated video is empty."
                )

            validate_media_file(
                output_path,
                "GENERATED VIDEO"
            )

            app.logger.info(
                "VIDEO RENDER SUCCESSFUL. Size: %s bytes",
                video_size
            )

        # --------------------------------------
        # RETURN VIDEO URL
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
            "size_bytes": video_size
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
# LOCAL STARTUP
# ==========================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
    
