from flask import Flask, request, jsonify, send_from_directory
import subprocess
import urllib.request
import uuid
import os
import tempfile
import textwrap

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
)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


# ==========================================
# DOWNLOAD FILES
# ==========================================

def download_file(url, destination, max_size):

    if not url or not url.startswith("https://"):
        raise ValueError("A valid HTTPS download URL is required.")

    request_obj = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"}
    )

    total = 0

    with urllib.request.urlopen(request_obj, timeout=60) as response:
        with open(destination, "wb") as output:

            while True:
                chunk = response.read(1024 * 1024)

                if not chunk:
                    break

                total += len(chunk)

                if total > max_size:
                    raise ValueError("Downloaded file exceeds size limit.")

                output.write(chunk)

    if total == 0:
        raise ValueError("Downloaded file is empty.")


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
            break_long_words=True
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
        "service": "FFmpeg Video Engine"
    }), 200


# ==========================================
# VIDEO RENDER ENGINE
# ==========================================

@app.route("/render", methods=["POST"])
def render():

    data = request.get_json(silent=True) or {}

    title = str(data.get("title") or "Daily Grace").strip()
    caption = str(data.get("text") or "").strip()
    audio_url = data.get("audio_url")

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

    video_id = str(uuid.uuid4())
    output_file = video_id + ".mp4"
    output_path = os.path.join(VIDEO_DIR, output_file)

    try:

        with tempfile.TemporaryDirectory() as temp_dir:

            background_file = os.path.join(temp_dir, "background.mp4")
            audio_file = os.path.join(temp_dir, "audio.mp3")
            title_file = os.path.join(temp_dir, "title.txt")
            caption_file = os.path.join(temp_dir, "caption.txt")

            # Download background and voice audio
            download_file(
                BACKGROUND_URL,
                background_file,
                200 * 1024 * 1024
            )

            download_file(
                audio_url,
                audio_file,
                50 * 1024 * 1024
            )

            # Prepare overlay text
            with open(title_file, "w", encoding="utf-8") as f:
                f.write(prepare_text(title, 20, 120))

            with open(caption_file, "w", encoding="utf-8") as f:
                f.write(prepare_text(caption, 30, 1200))

            # FFmpeg processing
            video_filter = (
                "scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={title_file}:"
                "expansion=none:"
                "fontcolor=white:fontsize=72:"
                "x=(w-text_w)/2:y=180:"
                "box=1:boxcolor=black@0.55:boxborderw=25,"
                f"drawtext=fontfile={FONT}:"
                f"textfile={caption_file}:"
                "expansion=none:"
                "fontcolor=white:fontsize=38:"
                "x=(w-text_w)/2:y=h-text_h-250:"
                "box=1:boxcolor=black@0.45:boxborderw=20"
            )

            command = [
                "ffmpeg",
                "-y",
                "-stream_loop", "-1",
                "-i", background_file,
                "-i", audio_file,
                "-vf", video_filter,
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

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600
            )

            if result.returncode != 0:
                raise RuntimeError(
                    "FFmpeg failed: " + result.stderr[-2500:]
                )

            if not os.path.exists(output_path):
                raise RuntimeError("FFmpeg did not create the video.")

            if os.path.getsize(output_path) == 0:
                raise RuntimeError("Generated video is empty.")

        video_url = PUBLIC_BASE_URL + "/videos/" + output_file

        return jsonify({
            "status": "success",
            "message": "Graceway video generated successfully.",
            "video_url": video_url,
            "video_id": video_id,
            "filename": output_file
        }), 200

    except Exception as error:

        if os.path.exists(output_path):
            os.remove(output_path)

        app.logger.exception("Video rendering failed")

        return jsonify({
            "status": "error",
            "message": str(error)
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

    if not filename.endswith(".mp4"):
        return jsonify({
            "status": "error",
            "message": "Invalid video format."
        }), 400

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
        port=10000
            )
    
