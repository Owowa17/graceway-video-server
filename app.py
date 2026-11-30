from flask import Flask, request, jsonify
import subprocess
import uuid
import os

app = Flask(__name__)

@app.route('/render', methods=['POST'])
def render():
    data = request.json
    title = data.get('title', 'Daily Grace')
    text = data.get('text', '')
    audio_url = data.get('audio_url') 
    
    bg_url = 'https://cdn.pixabay.com/video/2023/08/15/176349-854950754_large.mp4'
    
    output_file = f"{uuid.uuid4()}.mp4"
    
    command = [
        'ffmpeg', '-y',
        '-stream_loop', '-1', '-i', bg_url, 
        '-i', audio_url,                   
        '-vf', f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,drawtext=text='{title}':fontcolor=white:fontsize=80:x=(w-text_w)/2:y=200:box=1:boxcolor=black@0.5",
        '-c:v', 'libx264', '-tune', 'stillimage', '-c:a', 'aac', '-b:a', '192k',
        '-pix_fmt', 'yuv420p', '-shortest', output_file
    ]
    
    try:
        subprocess.run(command, check=True)
        return jsonify({"status": "success", "video_url": f"https://your-app.onrender.com/{output_file}"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=10000)
