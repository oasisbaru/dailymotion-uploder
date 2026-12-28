"""Ambil video di urutan.json dari Google Drive, potong, upload ke Dailymotion sesuai jatah harian.

  python upload.py          -> upload part berikutnya selama jatah 24 jam masih cukup
  python upload.py --cek    -> hanya tes login, playlist, dan baca urutan.json
"""
import json
import math
import os
import subprocess
import sys
import time

import requests

# ===== PENGATURAN =====
PART_SECONDS = 60 * 60          # panjang maksimal per part
DAILY_SECONDS = 9.5 * 60 * 60   # total durasi per 24 jam (batas Standard: 10 jam)
DAILY_UPLOADS = 15              # jumlah video per 24 jam
MAX_BYTES = 3_800_000_000       # di bawah batas 4 GB
CHANNEL = "people"
TAGS = "drive, upload, dailymotion"
DESCRIPTION = "."
PLAYLIST_PRIVATE = "true"       # "false" kalau playlist mau terlihat publik
# ======================

API = "https://api.dailymotion.com"
STATE_FILE = "state.json"
LIST_FILE = "urutan.json"
RESULT_FILE = "hasil.json"


class Ditolak(Exception):
    pass


def read_list():
    with open(LIST_FILE, encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"videos": {}, "uploads": [], "antre": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    if os.environ.get("GITHUB_ACTIONS"):
        # disimpan setiap selesai satu part, supaya tidak upload dobel kalau job mati
        files = [f for f in (STATE_FILE, RESULT_FILE) if os.path.exists(f)]
        subprocess.run(["git", "add", *files], check=True)
        subprocess.run(["git", "commit", "-qm", "update progres"], check=True)
        subprocess.run(["git", "pull", "-q", "--rebase"], check=True)
        subprocess.run(["git", "push", "-q"], check=True)


def login():
    r = requests.post(f"{API}/oauth/token", timeout=60, data={
        "grant_type": "password",
        "client_id": os.environ["DM_API_KEY"],
        "client_secret": os.environ["DM_API_SECRET"],
        "username": os.environ["DM_USERNAME"],
        "password": os.environ["DM_PASSWORD"],
        "scope": "manage_videos manage_playlists",
    })
    if r.status_code != 200 or "access_token" not in r.json():
        sys.exit(f"Login gagal ({r.status_code}): {r.text[:300]}")
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def download(file_id):
    import gdown
    path = f"src_{file_id}.mp4"
    if not os.path.exists(path):
        print(f"Download dari Drive: {file_id}")
        if not gdown.download(f"https://drive.google.com/uc?id={file_id}", path, quiet=True):
            sys.exit("Download gagal. Cek akses 'Siapa saja yang memiliki link', "
                     "atau Drive sedang membatasi download (coba lagi besok).")
    return path


def duration_of(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        check=True, capture_output=True, text=True).stdout
    return float(out.strip())


def cut(source, start, length):
    part = "part.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-i", source, "-t", str(length),
         "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", part],
        check=True)
    if os.path.getsize(part) > 4_000_000_000:
        sys.exit("Part lebih dari 4 GB. Kecilkan MAX_BYTES lalu hapus data video ini di state.json.")
    return part


def upload(path, title):
    headers = login()  # token baru tiap part
    r = requests.get(f"{API}/file/upload", headers=headers, timeout=60)
    r.raise_for_status()
    # curl mengirim file secara streaming, tidak dimuat ke RAM
    res = subprocess.run(
        ["curl", "-sS", "--fail", "-F", f"file=@{path}", r.json()["upload_url"]],
        check=True, capture_output=True, text=True)
    r = requests.post(f"{API}/me/videos", headers=login(), timeout=120, data={
        "url": json.loads(res.stdout)["url"],
        "title": title[:255],
        "tags": TAGS,
        "channel": CHANNEL,
        "description": DESCRIPTION,
        "published": "true",
        "private": "true",   # hanya yang punya link yang bisa menonton
        "is_created_for_kids": "false",
    })
    if not r.ok:
        raise Ditolak(f"Dailymotion menolak ({r.status_code}): {r.text[:300]}")
    return r.json()["id"]


def api(method, path, **kw):
    r = requests.request(method, API + path, headers=login(), timeout=60, **kw)
    r.raise_for_status()
    return r.json()


def private_link(video_id):
    for _ in range(5):
        pid = api("GET", f"/video/{video_id}", params={"fields": "private_id"}).get("private_id")
        if pid:
            return f"https://dai.ly/{pid}"
        time.sleep(10)
    return None


def playlist_id(name):
    page = 1
    while True:
        r = api("GET", "/me/playlists", params={"fields": "id,name", "limit": 100, "page": page})
        for p in r["list"]:
            if p["name"] == name:
                return p["id"]
        if not r.get("has_more"):
            break
        page += 1
    return api("POST", "/me/playlists", data={"name": name, "private": PLAYLIST_PRIVATE})["id"]


def lengkapi(state):
    """Ambil link dan masukkan ke playlist. Yang gagal dicoba lagi di jalan berikutnya."""
    for item in list(state["antre"]):
        try:
            if not item.get("link"):
                link = private_link(item["id"])
                if not link:
                    raise RuntimeError("private_id belum tersedia")
                hasil = {}
                if os.path.exists(RESULT_FILE):
                    with open(RESULT_FILE, encoding="utf-8") as f:
                        hasil = json.load(f)
                hasil.setdefault(item["folder"], []).append(link)
                with open(RESULT_FILE, "w", encoding="utf-8") as f:
                    json.dump(hasil, f, indent=2, ensure_ascii=False)
                item["link"] = link
                print(f"Link: {link}")
            api("POST", f"/playlist/{playlist_id(item['folder'])}/videos/{item['id']}")
            state["antre"].remove(item)
        except (requests.RequestException, RuntimeError, KeyError) as e:
            print(f"Link/playlist belum berhasil, dicoba lagi nanti: {e}")
            break  # berhenti supaya urutan tetap terjaga
        finally:
            save_state(state)


def main():
    videos = read_list()
    if "--cek" in sys.argv:
        me = api("GET", "/me", params={"fields": "username"})
        api("GET", "/me/playlists", params={"fields": "id,name"})
        print(f"Login OK: {me['username']}. Daftar: {len(videos)} video.")
        return

    state = load_state()
    if state["antre"]:
        lengkapi(state)
    if time.time() < state.get("pause_until", 0):
        print("Masih jeda setelah ditolak Dailymotion.")
        return
    for video in videos:
        file_id, title = video["id"], video["judul"]
        info = state["videos"].get(file_id)
        while not info or info["done"] < info["total"]:
            day_ago = time.time() - 24 * 3600
            recent = [u for u in state["uploads"] if u["t"] > day_ago]
            left = DAILY_SECONDS - sum(u["sec"] for u in recent)
            if info:
                start = info["done"] * info["part_len"]
                length = min(info["part_len"], info["duration"] - start)
            else:
                length = PART_SECONDS
            if len(recent) >= DAILY_UPLOADS or length > left:
                print("Jatah 24 jam belum cukup untuk part berikutnya. Selesai dulu.")
                return

            source = download(file_id)
            if not info:
                duration = duration_of(source)
                # video bitrate tinggi dipotong lebih pendek supaya tidak lewat 2 GB
                part_len = min(PART_SECONDS, int(duration * MAX_BYTES / os.path.getsize(source)))
                total = max(1, math.ceil((duration - 10) / part_len))  # buang sisa < 10 detik
                info = {"title": title, "duration": duration, "part_len": part_len,
                        "total": total, "done": 0}
                state["videos"][file_id] = info
                continue  # hitung ulang dengan durasi asli

            part = cut(source, start, info["part_len"])
            sec = duration_of(part)
            number = info["done"] + 1
            name = f"{title} - Part {number}" if info["total"] > 1 else title
            print(f"Upload: {name} ({number}/{info['total']})")
            try:
                video_id = upload(part, name)
            except Ditolak as e:
                state["pause_until"] = time.time() + 24 * 3600
                save_state(state)
                sys.exit(str(e))
            print(f"OK: https://www.dailymotion.com/video/{video_id}")
            os.remove(part)
            info["done"] = number
            state["uploads"] = recent + [{"t": time.time(), "sec": sec, "id": video_id}]
            state["antre"].append({"id": video_id, "folder": video["folder"]})
            save_state(state)  # catat dulu, supaya tidak upload dobel
            lengkapi(state)

        source = f"src_{file_id}.mp4"
        if os.path.exists(source):
            os.remove(source)  # hemat disk
    print("Semua video di daftar sudah terupload.")


if __name__ == "__main__":
    main()
