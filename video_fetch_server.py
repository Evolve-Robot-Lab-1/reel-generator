#!/usr/bin/env python3
"""Local server: serves reel editor + downloads YouTube/Instagram videos via yt-dlp."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Flask, jsonify, redirect, request, send_file, send_from_directory

try:
    import yt_dlp
except ImportError as exc:
    raise SystemExit("Install yt-dlp: pip3 install yt-dlp") from exc

APP_DIR = Path(__file__).resolve().parent
CACHE_DIR = APP_DIR / ".video_cache"
CACHE_DIR.mkdir(exist_ok=True)

META_CONFIG_FILE = CACHE_DIR / "meta_config.json"
IG_SESSION_FILE = CACHE_DIR / "instagram_session.json"
OAUTH_STATE_FILE = CACHE_DIR / "oauth_state.txt"

GRAPH_API = "https://graph.facebook.com/v21.0"
REDIRECT_URI = "http://localhost:8000/auth/instagram/callback"
IG_SCOPES = ",".join(
    [
        "instagram_basic",
        "instagram_content_publish",
        "instagram_manage_insights",
        "pages_show_list",
        "pages_read_engagement",
        "business_management",
    ]
)

app = Flask(__name__)

ALLOWED_PATTERNS = (
    r"(youtube\.com|youtu\.be|m\.youtube\.com)",
    r"(instagram\.com|instagr\.am)",
)


def is_allowed_url(url: str) -> bool:
    url_lower = url.lower().strip()
    return any(re.search(pat, url_lower) for pat in ALLOWED_PATTERNS)


def cache_key(url: str) -> str:
    return hashlib.sha256(url.strip().encode()).hexdigest()[:20]


def cached_file(url: str) -> Path | None:
    key = cache_key(url)
    for path in CACHE_DIR.glob(f"{key}.*"):
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def ydl_base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "socket_timeout": 30,
    }


def extract_info(url: str) -> dict:
    opts = {**ydl_base_opts(), "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def download_video(url: str) -> Path:
    existing = cached_file(url)
    if existing:
        return existing

    key = cache_key(url)
    out_tpl = str(CACHE_DIR / f"{key}.%(ext)s")
    opts = {
        **ydl_base_opts(),
        "format": (
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=1080]+bestaudio/"
            "best[height<=1080]/best"
        ),
        "outtmpl": out_tpl,
        "merge_output_format": "mp4",
    }

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info))
        if not path.exists():
            matches = list(CACHE_DIR.glob(f"{key}.*"))
            if not matches:
                raise FileNotFoundError("Download finished but file not found.")
            path = matches[0]
        return path


# --- Meta / Instagram -------------------------------------------------------

def load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return None


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2))


def load_meta_config() -> dict | None:
    return load_json(META_CONFIG_FILE)


def load_ig_session() -> dict | None:
    return load_json(IG_SESSION_FILE)


def graph_request(method: str, path: str, params: dict | None = None) -> dict:
    params = params or {}
    if method == "GET":
        url = f"{GRAPH_API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, method="GET")
    else:
        url = f"{GRAPH_API}{path}"
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            payload = json.loads(body)
            message = payload.get("error", {}).get("message", body)
        except json.JSONDecodeError:
            message = body
        raise RuntimeError(message) from exc


def exchange_code_for_session(code: str) -> dict:
    config = load_meta_config()
    if not config:
        raise RuntimeError("Meta app not configured. Save App ID and App Secret first.")

    app_id = config["app_id"]
    app_secret = config["app_secret"]

    token = graph_request(
        "GET",
        "/oauth/access_token",
        {
            "client_id": app_id,
            "client_secret": app_secret,
            "redirect_uri": REDIRECT_URI,
            "code": code,
        },
    )

    short_token = token["access_token"]
    long_token = graph_request(
        "GET",
        "/oauth/access_token",
        {
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": short_token,
        },
    )

    access_token = long_token["access_token"]
    expires_in = long_token.get("expires_in", 60 * 60 * 24 * 60)

    pages = graph_request(
        "GET",
        "/me/accounts",
        {
            "fields": "id,name,access_token,instagram_business_account",
            "access_token": access_token,
        },
    ).get("data", [])

    ig_page = None
    for page in pages:
        if page.get("instagram_business_account"):
            ig_page = page
            break

    if not ig_page:
        raise RuntimeError(
            "No Instagram Business/Creator account linked to your Facebook Page. "
            "Link IG to a Page in Meta Business settings, then reconnect."
        )

    ig_user_id = ig_page["instagram_business_account"]["id"]
    page_token = ig_page.get("access_token") or access_token
    profile = graph_request(
        "GET",
        f"/{ig_user_id}",
        {"fields": "username,name,profile_picture_url", "access_token": page_token},
    )

    session = {
        "connected": True,
        "connected_at": int(time.time()),
        "expires_at": int(time.time()) + int(expires_in),
        "ig_user_id": ig_user_id,
        "username": profile.get("username"),
        "name": profile.get("name"),
        "page_id": ig_page.get("id"),
        "page_name": ig_page.get("name"),
        "access_token": page_token,
    }
    save_json(IG_SESSION_FILE, session)
    return session


def require_ig_session() -> dict:
    session = load_ig_session()
    if not session or not session.get("access_token"):
        raise RuntimeError("Instagram not connected.")
    if session.get("expires_at", 0) < time.time():
        raise RuntimeError("Instagram token expired. Click Connect again.")
    return session


@app.route("/api/instagram/config", methods=["POST", "OPTIONS"])
def instagram_config():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    app_id = (payload.get("app_id") or "").strip()
    app_secret = (payload.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        return jsonify({"error": "App ID and App Secret are required."}), 400

    save_json(META_CONFIG_FILE, {"app_id": app_id, "app_secret": app_secret})
    return jsonify({"ok": True, "app_id": app_id})


@app.route("/api/instagram/status")
def instagram_status():
    config = load_meta_config()
    session = load_ig_session()
    connected = bool(session and session.get("access_token"))
    expired = connected and session.get("expires_at", 0) < time.time()

    return jsonify(
        {
            "configured": bool(config),
            "app_id": (config or {}).get("app_id"),
            "connected": connected and not expired,
            "expired": expired,
            "username": (session or {}).get("username"),
            "name": (session or {}).get("name"),
            "ig_user_id": (session or {}).get("ig_user_id"),
            "page_name": (session or {}).get("page_name"),
            "expires_at": (session or {}).get("expires_at"),
            "redirect_uri": REDIRECT_URI,
        }
    )


@app.route("/auth/instagram/connect")
def instagram_connect():
    config = load_meta_config()
    if not config:
        return redirect("/reel_creator.html?instagram=error&msg=Configure+Meta+app+first")

    state = secrets.token_urlsafe(24)
    OAUTH_STATE_FILE.write_text(state)

    params = urllib.parse.urlencode(
        {
            "client_id": config["app_id"],
            "redirect_uri": REDIRECT_URI,
            "scope": IG_SCOPES,
            "response_type": "code",
            "state": state,
        }
    )
    return redirect(f"https://www.facebook.com/v21.0/dialog/oauth?{params}")


@app.route("/auth/instagram/callback")
def instagram_callback():
    error = request.args.get("error_description") or request.args.get("error")
    if error:
        return redirect(f"/reel_creator.html?instagram=error&msg={urllib.parse.quote(error)}")

    code = request.args.get("code", "")
    state = request.args.get("state", "")
    expected = OAUTH_STATE_FILE.read_text().strip() if OAUTH_STATE_FILE.exists() else ""
    if not code or not state or state != expected:
        return redirect("/reel_creator.html?instagram=error&msg=Invalid+OAuth+state")

    try:
        exchange_code_for_session(code)
        return redirect("/reel_creator.html?instagram=connected")
    except Exception as exc:  # noqa: BLE001
        return redirect(f"/reel_creator.html?instagram=error&msg={urllib.parse.quote(str(exc))}")


@app.route("/api/instagram/disconnect", methods=["POST"])
def instagram_disconnect():
    if IG_SESSION_FILE.exists():
        IG_SESSION_FILE.unlink()
    return jsonify({"ok": True})


@app.route("/api/instagram/insights")
def instagram_insights():
    try:
        session = require_ig_session()
        token = session["access_token"]
        ig_user_id = session["ig_user_id"]

        media = graph_request(
            "GET",
            f"/{ig_user_id}/media",
            {
                "fields": "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink",
                "limit": 12,
                "access_token": token,
            },
        ).get("data", [])

        reels = []
        for item in media:
            if item.get("media_product_type") != "REELS" and item.get("media_type") != "VIDEO":
                continue
            metrics = {}
            try:
                insights = graph_request(
                    "GET",
                    f"/{item['id']}/insights",
                    {
                        "metric": "impressions,reach,plays,saved,shares,total_interactions",
                        "access_token": token,
                    },
                ).get("data", [])
                metrics = {m["name"]: m["values"][0]["value"] for m in insights if m.get("values")}
            except RuntimeError:
                metrics = {}

            reels.append(
                {
                    "id": item.get("id"),
                    "caption": item.get("caption", "")[:120],
                    "permalink": item.get("permalink"),
                    "timestamp": item.get("timestamp"),
                    "likes": item.get("like_count"),
                    "comments": item.get("comments_count"),
                    "metrics": metrics,
                }
            )

        reels.sort(
            key=lambda r: r["metrics"].get("plays", r["metrics"].get("reach", 0)),
            reverse=True,
        )
        return jsonify({"reels": reels, "username": session.get("username")})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400


@app.route("/api/instagram/publish", methods=["POST", "OPTIONS"])
def instagram_publish():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    video_url = (payload.get("video_url") or "").strip()
    caption = (payload.get("caption") or "").strip()
    if not video_url:
        return jsonify({"error": "Public video URL is required."}), 400

    try:
        session = require_ig_session()
        token = session["access_token"]
        ig_user_id = session["ig_user_id"]

        created = graph_request(
            "POST",
            f"/{ig_user_id}/media",
            {
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "access_token": token,
            },
        )

        published = graph_request(
            "POST",
            f"/{ig_user_id}/media_publish",
            {"creation_id": created["id"], "access_token": token},
        )
        return jsonify({"ok": True, "media_id": published.get("id"), "creation_id": created.get("id")})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400


# --- HTTP middleware / routes -----------------------------------------------
def cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "service": "video_fetch_server", "yt_dlp": yt_dlp.version.__version__})


@app.route("/api/fetch-info", methods=["POST", "OPTIONS"])
def fetch_info():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Missing URL."}), 400
    if not is_allowed_url(url):
        return jsonify({"error": "Only YouTube and Instagram links are supported."}), 400

    try:
        info = extract_info(url)
        return jsonify(
            {
                "title": info.get("title") or "video",
                "duration": info.get("duration"),
                "platform": info.get("extractor_key") or info.get("extractor"),
                "thumbnail": info.get("thumbnail"),
                "uploader": info.get("uploader") or info.get("channel"),
                "cached": cached_file(url) is not None,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@app.route("/api/fetch-video", methods=["POST", "OPTIONS"])
def fetch_video():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Missing URL."}), 400
    if not is_allowed_url(url):
        return jsonify({"error": "Only YouTube and Instagram links are supported."}), 400

    try:
        path = download_video(url)
        info = extract_info(url)
        title = re.sub(r"[^\w\s-]", "", info.get("title") or "video")[:80].strip() or "video"
        return send_file(
            path,
            mimetype="video/mp4",
            as_attachment=False,
            download_name=f"{title}.mp4",
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


# --- Speech-to-text + caption generation ------------------------------------

_whisper_model = None

STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
    "is", "are", "was", "were", "be", "been", "being", "have", "has", "had", "do", "does",
    "did", "will", "would", "could", "should", "may", "might", "must", "shall", "can",
    "this", "that", "these", "those", "i", "you", "he", "she", "it", "we", "they", "my",
    "your", "his", "her", "its", "our", "their", "what", "which", "who", "whom", "when",
    "where", "why", "how", "all", "each", "every", "both", "few", "more", "most", "other",
    "some", "such", "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very",
    "just", "also", "now", "here", "there", "then", "once", "from", "up", "down", "out",
    "about", "into", "over", "after", "before", "between", "under", "again", "further",
    "once", "because", "while", "during", "through", "above", "below", "any", "if", "as",
    "by", "off", "re", "ve", "ll", "don", "t", "s", "m", "re", "like", "get", "got", "go",
    "going", "went", "know", "think", "see", "want", "really", "yeah", "um", "uh",
}

HASHTAG_TOPICS = {
    "travel": ["#travel", "#wanderlust", "#explore", "#travelreels"],
    "food": ["#food", "#foodie", "#cooking", "#recipe"],
    "fitness": ["#fitness", "#workout", "#gym", "#health"],
    "tech": ["#tech", "#technology", "#coding", "#ai"],
    "fashion": ["#fashion", "#style", "#ootd", "#fashionreels"],
    "beauty": ["#beauty", "#makeup", "#skincare", "#grwm"],
    "business": ["#business", "#entrepreneur", "#startup", "#success"],
    "motivation": ["#motivation", "#mindset", "#inspiration", "#goals"],
    "comedy": ["#comedy", "#funny", "#humor", "#lol"],
    "music": ["#music", "#song", "#cover", "#musician"],
    "dance": ["#dance", "#dancing", "#dancereels", "#choreography"],
    "education": ["#learn", "#education", "#tips", "#howto"],
}


def get_whisper_model():
    global _whisper_model
    if _whisper_model is None:
        import whisper

        _whisper_model = whisper.load_model("tiny")
    return _whisper_model


def extract_audio_clip(video_path: Path, audio_path: Path, start: float = 0.0, end: float | None = None) -> None:
    cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", str(video_path), "-vn", "-ar", "16000", "-ac", "1"]
    if end is not None and end > start:
        cmd.extend(["-t", str(end - start)])
    cmd.append(str(audio_path))
    subprocess.run(cmd, check=True, capture_output=True)


def transcribe_with_google_chunks(audio_path: Path) -> dict:
    import speech_recognition as sr
    from pydub import AudioSegment

    audio = AudioSegment.from_wav(str(audio_path))
    recognizer = sr.Recognizer()
    chunk_ms = 4500
    segments = []
    full_parts = []

    with tempfile.TemporaryDirectory(dir=CACHE_DIR) as tmp:
        tmp_path = Path(tmp)
        for index, start_ms in enumerate(range(0, len(audio), chunk_ms)):
            end_ms = min(start_ms + chunk_ms, len(audio))
            chunk = audio[start_ms:end_ms]
            if len(chunk) < 400:
                continue
            chunk_file = tmp_path / f"chunk_{index}.wav"
            chunk.export(chunk_file, format="wav")
            with sr.AudioFile(str(chunk_file)) as source:
                recorded = recognizer.record(source)
            try:
                text = recognizer.recognize_google(recorded).strip()
            except sr.UnknownValueError:
                continue
            except sr.RequestError as exc:
                raise RuntimeError(f"Speech API error: {exc}") from exc

            if not text:
                continue
            segments.append(
                {
                    "start": round(start_ms / 1000, 2),
                    "end": round(end_ms / 1000, 2),
                    "text": text,
                }
            )
            full_parts.append(text)

    return {"transcript": " ".join(full_parts).strip(), "segments": segments}


def transcribe_video_file(video_path: Path, start: float = 0.0, end: float | None = None) -> dict:
    with tempfile.TemporaryDirectory(dir=CACHE_DIR) as tmp:
        audio_path = Path(tmp) / "audio.wav"
        extract_audio_clip(video_path, audio_path, start, end)

        try:
            model = get_whisper_model()
            result = model.transcribe(str(audio_path), word_timestamps=False)
            segments = []
            for seg in result.get("segments", []):
                segments.append(
                    {
                        "start": round(float(seg["start"]), 2),
                        "end": round(float(seg["end"]), 2),
                        "text": seg["text"].strip(),
                    }
                )
            return {
                "transcript": result.get("text", "").strip(),
                "segments": [s for s in segments if s["text"]],
                "engine": "whisper",
            }
        except Exception:
            result = transcribe_with_google_chunks(audio_path)
            result["engine"] = "google"
            if not result["segments"]:
                raise RuntimeError(
                    "Could not transcribe audio. Speak clearly, check internet, or fix Whisper install."
                )
            return result


def extract_keywords(text: str, limit: int = 6) -> list[str]:
    words = re.findall(r"[a-zA-Z]{4,}", text.lower())
    freq: dict[str, int] = {}
    for word in words:
        if word in STOP_WORDS:
            continue
        freq[word] = freq.get(word, 0) + 1
    ranked = sorted(freq.items(), key=lambda item: item[1], reverse=True)
    return [word for word, _ in ranked[:limit]]


def generate_hashtags(keywords: list[str]) -> str:
    tags = ["#reels", "#instagramreels", "#viral", "#fyp"]
    for keyword, topic_tags in HASHTAG_TOPICS.items():
        if any(keyword in k or k in keyword for k in keywords):
            tags.extend(topic_tags[:2])
    for word in keywords[:4]:
        tag = re.sub(r"[^a-z0-9]", "", word.lower())
        if len(tag) >= 4:
            tags.append(f"#{tag}")
    unique = []
    for tag in tags:
        if tag not in unique:
            unique.append(tag)
    return " ".join(unique[:12])


def build_instagram_caption(transcript: str) -> dict:
    clean = re.sub(r"\s+", " ", transcript).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    hook = sentences[0] if sentences else "New reel just dropped"
    if len(hook) > 110:
        hook = hook[:107].rstrip() + "..."

    value = sentences[1] if len(sentences) > 1 else ""
    if len(value) > 180:
        value = value[:177].rstrip() + "..."

    keywords = extract_keywords(clean)
    hashtags = generate_hashtags(keywords)
    cta = "Save this for later." if len(sentences) > 2 else "Follow for more."

    parts = [hook]
    if value:
        parts.append(value)
    parts.append(cta)
    parts.append(hashtags)
    caption = "\n\n".join(parts)

    return {"caption": caption, "hook": hook, "hashtags": hashtags, "keywords": keywords}


@app.route("/api/transcribe", methods=["POST", "OPTIONS"])
def transcribe_video():
    if request.method == "OPTIONS":
        return "", 204

    upload = request.files.get("video")
    if not upload:
        return jsonify({"error": "No video uploaded."}), 400

    try:
        trim_start = float(request.form.get("trim_start", 0) or 0)
        trim_end_raw = request.form.get("trim_end")
        trim_end = float(trim_end_raw) if trim_end_raw else None

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False, dir=CACHE_DIR) as tmp:
            upload.save(tmp.name)
            video_path = Path(tmp.name)

        result = transcribe_video_file(video_path, trim_start, trim_end)
        video_path.unlink(missing_ok=True)
        return jsonify(result)
    except subprocess.CalledProcessError as exc:
        return jsonify({"error": f"Audio extraction failed: {exc.stderr.decode(errors='ignore')[:200]}"}), 500
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@app.route("/api/generate-caption", methods=["POST", "OPTIONS"])
def generate_caption():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    transcript = (payload.get("transcript") or "").strip()
    if not transcript:
        return jsonify({"error": "Transcript is required."}), 400

    return jsonify(build_instagram_caption(transcript))


@app.route("/api/clear-cache", methods=["POST"])
def clear_cache():
    count = 0
    for path in CACHE_DIR.glob("*"):
        if path.is_file():
            path.unlink(missing_ok=True)
            count += 1
    return jsonify({"cleared": count})


@app.route("/")
def home():
    return send_from_directory(APP_DIR, "reel_creator.html")


@app.route("/<path:filename>")
def static_files(filename: str):
    return send_from_directory(APP_DIR, filename)


if __name__ == "__main__":
    print("Reel Creator:  http://localhost:8000/reel_creator.html")
    print("Dual Camera:   http://localhost:8000/dual_camera_recorder.html")
    print("API health:    http://localhost:8000/api/health")
    print("Instagram:     Connect in Reel Creator → Meta App ID required")
    print(f"OAuth redirect URI (add in Meta app): {REDIRECT_URI}")
    app.run(host="0.0.0.0", port=8000, debug=False)
