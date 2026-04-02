import os
import sys
import json
import shutil
import argparse
import subprocess
import random
import re
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, colorchooser
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# --- TAMBAHAN MODULE UNTUK INSTAGRAM DOWNLOADER ---
try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    import requests
    import time
    HAS_SELENIUM = True
except ImportError:
    HAS_SELENIUM = False

# --- SOLUSI AUDIO IG (SANGAT DIREKOMENDASIKAN) ---
try:
    import yt_dlp
    HAS_YTDLP = True
except ImportError:
    HAS_YTDLP = False

# --- TAMBAHAN MODULE UNTUK LIVE PREVIEW UI ---
try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
# -------------------------------------------------

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".webm"}

# ==========================================
# CORE PROCESSING LOGIC
# ==========================================

def check_bins() -> bool:
    """Memastikan FFmpeg dan FFprobe tersedia di sistem."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return False
    return True

def probe_media_info(media_path: Path) -> tuple[int, int, float, bool]:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=width,height,codec_type",
        "-of", "json",
        str(media_path),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(p.stdout)
        
        w = h = 0
        has_audio = False
        
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video" and w == 0:
                w = int(stream.get("width", 0))
                h = int(stream.get("height", 0))
            elif stream.get("codec_type") == "audio":
                has_audio = True
                
        duration = float(data.get("format", {}).get("duration") or 0.0)
        return w, h, duration, has_audio
    except Exception as e:
        raise RuntimeError(f"Gagal membaca meta {media_path.name}: {e}")

def compute_scaled_wm_size(wm_w: int, wm_h: int, target_h: int) -> tuple[int, int]:
    target_h = max(2, int(target_h))
    scaled_w = max(2, int(round(wm_w * (target_h / wm_h))))
    return scaled_w, target_h

def calculate_position(args, vw: int, vh: int, wm_w: int, wm_h: int) -> tuple[int, int]:
    pos = args.pos
    px = args.padx
    py = args.pady

    if 'left' in pos: x = px
    elif 'right' in pos: x = vw - wm_w - px
    else: x = (vw - wm_w) // 2 + px

    if 'top' in pos: y = py
    elif 'bottom' in pos: y = vh - wm_h - py
    else: y = (vh - wm_h) // 2 + py

    if not args.allow_crop:
        x = max(0, min(x, vw - wm_w))
        y = max(0, min(y, vh - wm_h))

    return int(x), int(y)

def get_dominant_color(video_path: Path) -> str:
    """Mengambil rata-rata warna dominan dari video (Smart Mode)."""
    if not HAS_PIL:
        return "#000000"
    out_jpg = Path(f"temp_color_{random.randint(1000,9999)}.jpg")
    cmd = ["ffmpeg", "-y", "-ss", "00:00:00.1", "-i", str(video_path), "-vframes", "1", "-vf", "scale=1:1", "-q:v", "2", str(out_jpg)]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        from PIL import Image
        img = Image.open(out_jpg)
        color = img.getpixel((0, 0))
        out_jpg.unlink(missing_ok=True)
        return f"#{color[0]:02x}{color[1]:02x}{color[2]:02x}"
    except Exception:
        out_jpg.unlink(missing_ok=True)
        return "#1e1e1e"

def build_ffmpeg_cmd(args, in_files: list, out_file: Path, wm_h_px: int, x_px: int, y_px: int, canvas_w: int, canvas_h: int, file_props: list, layer_file: Path = None, bg_color_hex: str = "#000000") -> list:
    filter_parts = []
    num_files = len(in_files)
    wm_idx = num_files
    layer_idx = num_files + 1
    
    concat_inputs = ""
    
    # 0. PERSIAPAN AUDIO & VIDEO SEBELUM DIGABUNG
    for i, prop in enumerate(file_props):
        dur = prop['dur']
        
        # LOGIKA RANDOM TRANSISI (Dip to Black / Dip to White) YANG 100% KOMPATIBEL
        fade_v = ""
        fade_a = ""
        if num_files > 1:
            t_dur = random.uniform(0.3, 0.6)
            if dur < t_dur * 2: t_dur = dur / 2.0
            t_color = random.choice(["black", "white"])
            
            # Fade in (kecuali video pertama)
            if i > 0:
                fade_v += f"fade=t=in:st=0:d={t_dur:.3f}:color={t_color},"
                fade_a += f"afade=t=in:st=0:d={t_dur:.3f},"
            # Fade out (kecuali video terakhir)
            if i < num_files - 1:
                fade_v += f"fade=t=out:st={max(0, dur-t_dur):.3f}:d={t_dur:.3f}:color={t_color},"
                fade_a += f"afade=t=out:st={max(0, dur-t_dur):.3f}:d={t_dur:.3f},"

        # NORMALISASI AUDIO:
        if prop["has_audio"]:
            filter_parts.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=start=0:end={dur:.3f},{fade_a}asetpts=PTS-STARTPTS[a{i}]")
        else:
            filter_parts.append(f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=start=0:end={dur:.3f},{fade_a}asetpts=PTS-STARTPTS[a{i}]")

        hflip_filter = "hflip," if getattr(args, 'enable_mirror', False) else ""

        # NORMALISASI VIDEO:
        if getattr(args, 'bg_mode', False):
            vid_w = int(canvas_w * (getattr(args, 'bg_scale', 80) / 100.0))
            vid_w = (vid_w // 2) * 2 
            
            filter_parts.append(f"color=c=black:s={canvas_w}x{canvas_h}:d={dur:.3f},format=yuva420p,colorchannelmixer=aa=0[trans_bg_{i}]")
            filter_parts.append(f"[{i}:v]{hflip_filter}fps=30,scale={vid_w}:-2,setsar=1,format=yuva420p[v_scaled_{i}]")
            filter_parts.append(f"[trans_bg_{i}][v_scaled_{i}]overlay=(W-w)/2:(H-h)/2,trim=start=0:end={dur:.3f},{fade_v}setpts=PTS-STARTPTS,format=yuva420p[v{i}]")
        else:
            filter_parts.append(f"color=c=black:s={canvas_w}x{canvas_h}:d={dur:.3f},format=yuv420p[base_bg_{i}]")
            filter_parts.append(f"[{i}:v]{hflip_filter}fps=30,scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=decrease,pad={canvas_w}:{canvas_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[v_scaled_{i}]")
            filter_parts.append(f"[base_bg_{i}][v_scaled_{i}]overlay=(W-w)/2:(H-h)/2,trim=start=0:end={dur:.3f},{fade_v}setpts=PTS-STARTPTS,format=yuv420p[v{i}]")
            
        concat_inputs += f"[v{i}][a{i}]"
        
    # 1. PENGGABUNGAN VIDEO (Standar dan Super Aman)
    if num_files > 1:
        filter_parts.append(f"{concat_inputs}concat=n={num_files}:v=1:a=1[concat_v_raw][concat_a_raw]")
        filter_parts.append(f"[concat_v_raw]setpts=N/FRAME_RATE/TB[concat_v]")
        filter_parts.append(f"[concat_a_raw]asetpts=N/SR/TB[concat_a]")
        stock_out = "[concat_v]"
        audio_out = "[concat_a]"
    else:
        filter_parts.append(f"[v0]setpts=N/FRAME_RATE/TB[concat_v]")
        filter_parts.append(f"[a0]asetpts=N/SR/TB[concat_a]")
        stock_out = "[concat_v]"
        audio_out = "[concat_a]"

    total_duration = sum(p["dur"] for p in file_props)
    
    # 2. BACKGROUND MODE & LAYERING (Diterapkan ke video yang sudah digabung)
    if getattr(args, 'bg_mode', False):
        if getattr(args, 'enable_layer', False) and layer_file:
            filter_parts.append(f"[{layer_idx}:v]fps=30,scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=increase,crop={canvas_w}:{canvas_h},trim=start=0:end={total_duration:.3f},setpts=PTS-STARTPTS[layer_bg]")
            filter_parts.append(f"color=c='{bg_color_hex}':s={canvas_w}x{canvas_h}:d={total_duration:.3f},format=rgba,colorchannelmixer=aa=0.85[color_tint]")
            filter_parts.append(f"[layer_bg][color_tint]overlay=shortest=1[base_bg]")
        else:
            filter_parts.append(f"color=c='{bg_color_hex}':s={canvas_w}x{canvas_h}:d={total_duration:.3f}[base_bg]")
            
        filter_parts.append(f"[base_bg]{stock_out}overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p[composited]")
        stock_out = "[composited]"
    else:
        if getattr(args, 'enable_layer', False) and layer_file:
            filter_parts.append(f"[{layer_idx}:v]fps=30,scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=increase,crop={canvas_w}:{canvas_h},trim=start=0:end={total_duration:.3f},setpts=PTS-STARTPTS[bg_raw]")
            filter_parts.append(f"{stock_out}format=yuva420p,colorchannelmixer=aa=0.9[stock_a]")
            filter_parts.append(f"[bg_raw][stock_a]overlay=shortest=1,format=yuv420p[composited]")
            stock_out = "[composited]"

    # 3. EFEK VISUAL FX (TIKTOK OPTIMIZED)
    if getattr(args, 'enable_fx', False):
        c_val = random.uniform(1.05, 1.15)
        s_val = random.uniform(1.10, 1.25)
        b_val = random.uniform(-0.02, 0.03)
        max_zoom = random.uniform(1.02, 1.06)
        
        fx_chain = f"eq=contrast={c_val:.2f}:saturation={s_val:.2f}:brightness={b_val:.2f},unsharp"
        fx_chain += f",zoompan=z='min(zoom+0.0005,{max_zoom:.3f})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={canvas_w}x{canvas_h}:fps=30"
        
        filter_parts.append(f"{stock_out}{fx_chain}[stock_fx]")
        stock_out = "[stock_fx]"

    # 4. 1-MINUTE SLOWDOWN
    apply_slowdown = getattr(args, 'one_minute', False) and (0 < total_duration < 60.0)
    if apply_slowdown:
        video_pts = 61.0 / total_duration
        filter_parts.append(f"{stock_out}setpts={video_pts:.5f}*PTS[stock_slow]")
        stock_out = "[stock_slow]"
        
        audio_tempo = total_duration / 61.0
        t = audio_tempo
        af_chain_list = []
        while t < 0.5:
            af_chain_list.append("atempo=0.5")
            t /= 0.5
        af_chain_list.append(f"atempo={t:.5f}")
        af_str = ",".join(af_chain_list)
        filter_parts.append(f"{audio_out}{af_str}[audio_slow]")
        audio_out = "[audio_slow]"

    # 5. AUTO CUT
    if getattr(args, 'enable_autocut', False):
        interval = float(getattr(args, 'cut_interval', 5.0))
        cut_dur = float(getattr(args, 'cut_duration', 1.0))
        cycle = interval + cut_dur
        
        filter_parts.append(f"{stock_out}select='lt(mod(t,{cycle}),{interval})',setpts=N/FRAME_RATE/TB[stock_cut]")
        stock_out = "[stock_cut]"
        filter_parts.append(f"{audio_out}aselect='lt(mod(t,{cycle}),{interval})',asetpts=N/SR/TB[audio_cut]")
        audio_out = "[audio_cut]"

    # 6. EFEK AUDIO FX (BROADCAST STANDARD)
    if getattr(args, 'enable_afx', False):
        mud_cut = random.uniform(-3.0, -1.0)
        pres_boost = random.uniform(1.5, 3.5)
        afx_chain = f"highpass=f=80,bass=g={mud_cut:.2f}:f=250,treble=g={pres_boost:.2f}:f=3000,acompressor=threshold=-15dB:ratio=3,loudnorm=I=-14:TP=-1.5"
        filter_parts.append(f"{audio_out}{afx_chain}[audio_fx]")
        audio_out = "[audio_fx]"

    # 7. PENEMPELAN WATERMARK & OPASITAS
    wm_h_px = (wm_h_px // 2) * 2
    wm_opacity_val = getattr(args, 'wm_opacity', 100) / 100.0
    
    filter_parts.append(f"[{wm_idx}:v]format=rgba,scale=-1:{wm_h_px},colorchannelmixer=aa={wm_opacity_val}[wm]")
    filter_parts.append(f"{stock_out}[wm]overlay=x={x_px}:y={y_px},format=yuv420p[vout]")

    final_filter_str = ";".join(filter_parts)

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for f in in_files:
        cmd.extend(["-i", str(f)])
        
    cmd.extend(["-i", str(args.watermark)])
    
    # Memastikan flag -an memblokir suara asli dari layer video
    if getattr(args, 'enable_layer', False) and layer_file:
        cmd.extend(["-stream_loop", "-1", "-an", "-i", str(layer_file)])
        
    cmd.extend([
        "-filter_complex", final_filter_str,
        "-map", "[vout]",
        "-map", audio_out,
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-c:a", "aac", "-b:a", "128k",
        str(out_file)
    ])
    
    return cmd

def process_one(args, main_file: Path, all_files: list, wm_size: tuple[int, int], layer_files: list, stop_event: threading.Event, active_procs: list, proc_lock: threading.Lock) -> tuple[str, bool, str]:
    if stop_event.is_set():
        return (main_file.name, False, "Dibatalkan oleh Force Stop")

    out_file = Path(args.output) / main_file.name
    try:
        in_files = [main_file]
        vw, vh, main_dur, main_has_audio = probe_media_info(main_file)
        file_props = [{"w": vw, "h": vh, "dur": main_dur, "has_audio": main_has_audio}]
        
        total_dur = main_dur
        
        # LOGIKA GABUNG OTOMATIS (Trigger: < 655 Detik, Target Gabungan: 60 - 90 Detik)
        if getattr(args, 'auto_concat', False) and main_dur < 655.0:
            available_files = [f for f in all_files if f != main_file]
            random.shuffle(available_files)
            
            for f in available_files:
                if total_dur >= 61.0: break # Berhenti mencari jika total sudah 1 menit lebih
                try:
                    fw, fh, fdur, faud = probe_media_info(f)
                    # Pastikan penambahan ini tidak melebihi 90 detik
                    if total_dur + fdur <= 90.0:
                        in_files.append(f)
                        file_props.append({"w": fw, "h": fh, "dur": fdur, "has_audio": faud})
                        total_dur += fdur
                except: pass
        
        # Override ukuran canvas jika Background Mode Aktif
        canvas_w, canvas_h = (1080, 1920) if getattr(args, 'bg_mode', False) else (vw, vh)
        canvas_w = (canvas_w // 2) * 2
        canvas_h = (canvas_h // 2) * 2
        
        wm_h_target = int(canvas_h * float(args.ratio))
        wm_w0, wm_h0 = wm_size
        wm_w_scaled, wm_h_scaled = compute_scaled_wm_size(wm_w0, wm_h0, wm_h_target)
        x, y = calculate_position(args, canvas_w, canvas_h, wm_w_scaled, wm_h_scaled)

        # Penentuan Warna Background
        bg_color_hex = "#000000"
        if getattr(args, 'bg_mode', False):
            if args.bg_type == "Manual":
                bg_color_hex = args.bg_color
            elif args.bg_type == "Random":
                bg_color_hex = f"#{random.randint(0, 0xFFFFFF):06x}"
            else: # Smart Mode
                bg_color_hex = get_dominant_color(main_file)

        layer_file = random.choice(layer_files) if getattr(args, 'enable_layer', False) and layer_files else None
        
        cmd = build_ffmpeg_cmd(args, in_files, out_file, wm_h_target, x, y, canvas_w, canvas_h, file_props, layer_file, bg_color_hex)
        
        if getattr(args, 'debug_mode', False):
            print(f"\n[DEBUG] Memproses: {main_file.name} (Menggabungkan {len(in_files)} file, Durasi: {total_dur:.1f}s)")
            
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        
        with proc_lock:
            active_procs.append(process)
            
        stdout, stderr = process.communicate()
        
        with proc_lock:
            if process in active_procs:
                active_procs.remove(process)

        if process.returncode != 0:
            if stop_event.is_set():
                return (main_file.name, False, "Dihentikan secara paksa (Force Stop)")
                
            if getattr(args, 'debug_mode', False):
                print(f"\n❌ [ERROR LOG] FFmpeg Output untuk {main_file.name}:\n{stderr}\n")
                
            err_msg = " ".join(stderr.strip().split("\n")[-2:])
            return (main_file.name, False, f"FFmpeg Error: {err_msg}")
            
        return (main_file.name, True, "")
    except Exception as e:
        return (main_file.name, False, str(e))

def send_to_telegram(token: str, chat_id: str, file_path: Path):
    try:
        if not file_path.exists(): return
        file_size_mb = file_path.stat().st_size / (1024 * 1024)
        if file_size_mb > 49.5:
            print(f"⚠️ Telegram Skip: '{file_path.name}' > 50MB.")
            return
            
        url = f"https://api.telegram.org/bot{token}/sendVideo"
        with open(file_path, 'rb') as video:
            res = requests.post(
                url, data={'chat_id': chat_id, 'caption': f"🎬 Sukses Render: {file_path.name}"}, 
                files={'video': video}, timeout=60
            )
        if res.status_code == 200:
            print(f"✈️ Berhasil dikirim ke Telegram: {file_path.name}")
    except Exception: pass

# --- UPDATE: MULTI-ACCOUNT DOWNLOADER (BATCH) ---
def download_instagram_videos(usernames: list, output_dir: Path, stop_event: threading.Event) -> int:
    print(f"\n🌐 Memulai Download Instagram untuk {len(usernames)} akun: {', '.join(usernames)}")
    
    links_to_download = [] # Menyimpan tuple (username, link)
    
    # LANGKAH 1: GUNAKAN SELENIUM UNTUK SCROLL & AMBIL LINK
    if HAS_SELENIUM:
        print("🔍 Membuka browser Chrome untuk mencari link video...")
        try:
            options = webdriver.ChromeOptions()
            profile_path = os.path.join(os.getcwd(), 'chrome_ig_profile')
            options.add_argument(f"user-data-dir={profile_path}")
            options.add_argument('--log-level=3')
            
            driver = webdriver.Chrome(options=options)
            driver.get("https://www.instagram.com/")
            print("⏳ Menunggu deteksi login (Silakan login di Chrome jika belum)...")
            
            while True:
                if stop_event.is_set():
                    driver.quit()
                    return 0
                try:
                    cookies = driver.get_cookies()
                    if any(cookie['name'] == 'sessionid' for cookie in cookies):
                        print("✅ Sesi login terdeteksi!")
                        break
                    time.sleep(2)
                except Exception:
                    print("❌ Browser ditutup.")
                    return 0
            
            # Loop melalui seluruh username yang diinput
            for username in usernames:
                if stop_event.is_set(): break
                
                print(f"\n👉 Menggulir halaman untuk mengekstrak link Reels dari @{username}...")
                target_url = f"https://www.instagram.com/{username}/reels/"
                driver.get(target_url)
                time.sleep(5)
                
                processed_links = set()
                last_height = driver.execute_script("return document.body.scrollHeight")
                
                while True:
                    if stop_event.is_set():
                        break
                    elements = driver.find_elements(By.TAG_NAME, 'a')
                    for el in elements:
                        try:
                            href = el.get_attribute('href')
                            if href and '/reel/' in href:
                                processed_links.add(href.split('?')[0])
                        except: pass
                        
                    driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                    time.sleep(3)
                    new_height = driver.execute_script("return document.body.scrollHeight")
                    if new_height == last_height:
                        break
                    last_height = new_height
                    
                # Masukkan link yang berhasil di-scrape beserta usernamenya
                for link in processed_links:
                    links_to_download.append((username, link))
                print(f"✅ Ditemukan {len(processed_links)} link video Reels dari @{username}.")
                
            driver.quit()
            
        except Exception as e:
            print(f"❌ Error Browser (Selenium): {e}")
            return 0
    else:
        print("⚠️ Modul 'selenium' tidak ditemukan. Mencoba download profil langsung (Beresiko diblokir IG).")
        for username in usernames:
            links_to_download.append((username, f"https://www.instagram.com/{username}/reels/"))

    if not links_to_download:
        print("❌ Tidak ada video yang ditemukan.")
        return 0

    # LANGKAH 2: GUNAKAN YT-DLP UNTUK DOWNLOAD HIGH RES DARI SEMUA LINK
    if HAS_YTDLP:
        print(f"\n📥 Memulai proses download {len(links_to_download)} video secara pararel (Multithreading)...")
        output_dir.mkdir(parents=True, exist_ok=True)
        
        def my_hook(d):
            if stop_event.is_set():
                raise Exception("Dihentikan secara paksa oleh Force Stop")
        
        # --- OPTIMASI YT-DLP ---
        ydl_opts_base = {
            'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
            'ignoreerrors': True,
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'progress_hooks': [my_hook],
            'concurrent_fragment_downloads': 3,
            'socket_timeout': 15,
            'retries': 3
        }
        
        downloaded_count = 0
        failed_count = 0

        def download_single(item):
            user, link = item
            if stop_event.is_set(): return False
            try:
                # Modifikasi outtmpl untuk memasukkan username pengunggah video ke nama file
                current_opts = ydl_opts_base.copy()
                current_opts['outtmpl'] = str(output_dir / f'IG_{user}_%(id)s.%(ext)s')
                
                with yt_dlp.YoutubeDL(current_opts) as ydl:
                    ydl.download([link])
                return True
            except Exception:
                return False

        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(download_single, item): item for item in links_to_download}
            
            for fut in as_completed(futures):
                if stop_event.is_set():
                    break
                
                item = futures[fut]
                user, link = item
                try:
                    vid_id = [x for x in link.split('/') if x][-1]
                except:
                    vid_id = "video"

                if fut.result():
                    downloaded_count += 1
                    print(f"✅ Downloaded ({downloaded_count}/{len(links_to_download)}): IG_{user}_{vid_id}")
                else:
                    failed_count += 1
                    print(f"❌ Failed: IG_{user}_{vid_id}")
                
        if stop_event.is_set():
            print("\n🛑 Proses download dihentikan.")
            return downloaded_count
            
        print(f"\n🎉 Selesai! Berhasil didownload: {downloaded_count} video | Gagal: {failed_count}.")
        return downloaded_count
    else:
        print("❌ Modul 'yt-dlp' tidak ditemukan. Harap install yt-dlp untuk fitur download.")
        return 0

# ==========================================
# GUI APPLICATION CLASSS (TKINTER)
# ==========================================

class PrintRedirector:
    def __init__(self, text_widget):
        self.text_widget = text_widget

    def write(self, string):
        self.text_widget.configure(state='normal')
        self.text_widget.insert(tk.END, string)
        self.text_widget.see(tk.END)
        self.text_widget.configure(state='disabled')

    def flush(self): pass

class ConfigObj: pass

class WatermarkerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("🎬 Batch Video Watermarker Pro - Ultimate Edition")
        self.geometry("1150x740") 
        self.configure(padx=10, pady=10)
        
        style = ttk.Style()
        style.theme_use('clam')
        
        self.config_file = Path("config.json")
        self.args = ConfigObj()
        self.load_config()
        
        self.stop_event = threading.Event()
        self.active_processes = []
        self.process_lock = threading.Lock()
        
        self.create_widgets()
        
        sys.stdout = PrintRedirector(self.console_text)
        sys.stderr = sys.stdout
        
        print("🎉 Selamat Datang di Batch Video Watermarker Pro GUI!")
        if not check_bins():
            messagebox.showerror("Error", "FFmpeg atau FFprobe tidak ditemukan di PATH sistem Anda!")
        
        if not HAS_YTDLP:
            print("⚠️ PENTING: Modul 'yt-dlp' belum terinstall. Fitur Download IG mungkin tidak akan menghasilkan suara.")
            print("💡 Jalankan di terminal: pip install yt-dlp")

    def load_config(self):
        self.args.input = "videos"
        self.args.watermark = "img/wm.png"
        self.args.output = "output"
        self.args.layer_dir = "vidlayer"
        self.args.pos = "bottom-center"
        self.args.padx = 0
        self.args.pady = 25
        self.args.ratio = 0.18
        self.args.workers = max(1, (os.cpu_count() or 4) // 4)
        self.args.crf = 20
        self.args.preset = "fast"
        self.args.allow_crop = True
        
        # Fitur Tambahan Baru
        self.args.wm_opacity = 100
        self.args.enable_mirror = False
        
        # Fitur Advanced
        self.args.auto_concat = False
        self.args.one_minute = False
        self.args.enable_layer = False
        self.args.enable_fx = False
        self.args.enable_afx = False
        self.args.enable_autocut = False
        self.args.cut_interval = 5.0
        self.args.cut_duration = 1.0
        self.args.debug_mode = False
        
        # Fitur Background Mode (TikTok Style)
        self.args.bg_mode = False
        self.args.bg_type = "Smart Mode"
        self.args.bg_color = "#1e1e1e"
        self.args.bg_scale = 80
        
        # Telegram & IG
        self.args.enable_tg = False
        self.args.tg_token = ""
        self.args.tg_chat_id = ""
        
        if self.config_file.exists():
            try:
                with open(self.config_file, "r") as f:
                    data = json.load(f)
                    for k, v in data.items():
                        setattr(self.args, k, v)
            except: pass

    def save_config(self):
        self.update_args_from_ui()
        try:
            with open(self.config_file, "w") as f:
                json.dump(vars(self.args), f, indent=4)
        except: pass

    def create_widgets(self):
        self.var_input = tk.StringVar(value=self.args.input)
        self.var_wm = tk.StringVar(value=self.args.watermark)
        self.var_output = tk.StringVar(value=self.args.output)
        self.var_layer = tk.StringVar(value=self.args.layer_dir)
        self.var_pos = tk.StringVar(value=self.args.pos)
        self.var_padx = tk.StringVar(value=str(self.args.padx))
        self.var_pady = tk.StringVar(value=str(self.args.pady))
        self.var_ratio = tk.StringVar(value=str(self.args.ratio))
        self.var_workers = tk.StringVar(value=str(self.args.workers))
        self.var_wm_opacity = tk.StringVar(value=str(getattr(self.args, 'wm_opacity', 100)))
        
        self.var_mirror = tk.BooleanVar(value=getattr(self.args, 'enable_mirror', False))
        self.var_auto_concat = tk.BooleanVar(value=getattr(self.args, 'auto_concat', False))
        self.var_1m = tk.BooleanVar(value=self.args.one_minute)
        self.var_en_layer = tk.BooleanVar(value=self.args.enable_layer)
        self.var_fx = tk.BooleanVar(value=self.args.enable_fx)
        self.var_afx = tk.BooleanVar(value=self.args.enable_afx)
        self.var_autocut = tk.BooleanVar(value=self.args.enable_autocut)
        self.var_cut_ivl = tk.StringVar(value=str(self.args.cut_interval))
        self.var_cut_dur = tk.StringVar(value=str(self.args.cut_duration))
        self.var_debug = tk.BooleanVar(value=getattr(self.args, 'debug_mode', False))
        
        self.var_bg_mode = tk.BooleanVar(value=self.args.bg_mode)
        self.var_bg_type = tk.StringVar(value=self.args.bg_type)
        self.var_bg_color = tk.StringVar(value=self.args.bg_color)
        self.var_bg_scale = tk.IntVar(value=self.args.bg_scale)
        
        self.var_tg = tk.BooleanVar(value=self.args.enable_tg)
        self.var_tg_token = tk.StringVar(value=self.args.tg_token)
        self.var_tg_chat = tk.StringVar(value=self.args.tg_chat_id)
        self.var_ig_user = tk.StringVar()

        paned_top = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        paned_top.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        notebook = ttk.Notebook(paned_top)
        paned_top.add(notebook, weight=3)

        # === TAB 1: PENGATURAN UTAMA ===
        tab1 = ttk.Frame(notebook, padding=10)
        notebook.add(tab1, text="📁 Pengaturan Utama")
        self.make_file_row(tab1, "Folder Input Video:", self.var_input, True)
        self.make_file_row(tab1, "File Gambar Watermark:", self.var_wm, False)
        self.make_file_row(tab1, "Folder Output Render:", self.var_output, True)
        
        f_grid = ttk.Frame(tab1)
        f_grid.pack(fill=tk.X, pady=10)
        ttk.Label(f_grid, text="Posisi WM:").grid(row=0, column=0, sticky=tk.W, padx=5, pady=5)
        ttk.Combobox(f_grid, textvariable=self.var_pos, values=["top-left", "top-center", "top-right", "center", "bottom-left", "bottom-center", "bottom-right"], state="readonly").grid(row=0, column=1, sticky=tk.W, padx=5)
        ttk.Label(f_grid, text="Rasio Ukuran:").grid(row=0, column=2, sticky=tk.W, padx=5)
        ttk.Entry(f_grid, textvariable=self.var_ratio, width=10).grid(row=0, column=3, sticky=tk.W, padx=5)
        ttk.Label(f_grid, text="Margin X:").grid(row=1, column=0, sticky=tk.W, padx=5, pady=5)
        ttk.Entry(f_grid, textvariable=self.var_padx, width=10).grid(row=1, column=1, sticky=tk.W, padx=5)
        ttk.Label(f_grid, text="Margin Y:").grid(row=1, column=2, sticky=tk.W, padx=5)
        ttk.Entry(f_grid, textvariable=self.var_pady, width=10).grid(row=1, column=3, sticky=tk.W, padx=5)
        
        ttk.Label(f_grid, text="Jumlah Thread:").grid(row=2, column=0, sticky=tk.W, padx=5, pady=5)
        ttk.Spinbox(f_grid, from_=1, to=64, textvariable=self.var_workers, width=8).grid(row=2, column=1, sticky=tk.W, padx=5)
        
        # Fitur Opasitas
        ttk.Label(f_grid, text="Opasitas WM (%):").grid(row=2, column=2, sticky=tk.W, padx=5, pady=5)
        ttk.Spinbox(f_grid, from_=10, to=100, textvariable=self.var_wm_opacity, width=10).grid(row=2, column=3, sticky=tk.W, padx=5)

        # === TAB 2: FITUR CANGGIH ===
        tab2 = ttk.Frame(notebook, padding=10)
        notebook.add(tab2, text="✨ Fitur Canggih")
        
        # Area Efek Video & Audio
        f_fx = ttk.Frame(tab2)
        f_fx.pack(fill=tk.X, pady=(0, 5))
        
        # Fitur Mirror
        ttk.Checkbutton(f_fx, text="🪞 Mirror Video (Balik Kiri-Kanan)", variable=self.var_mirror).pack(anchor=tk.W, pady=2)
        
        ttk.Checkbutton(f_fx, text="🔁 Auto Concat (Gabung acak video < 655s jadi 1-1.5 Menit)", variable=self.var_auto_concat).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(f_fx, text="⏱️ 1-Minute Generator (Perlambat video < 60s menjadi 61s)", variable=self.var_1m).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(f_fx, text="✨ Efek Visual FX (Random Zoom, Contrast, Color, Hue)", variable=self.var_fx).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(f_fx, text="🎵 Efek Audio FX (Random Equalizer & Volume)", variable=self.var_afx).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(f_fx, text="🐛 Mode Debug (Cetak detail error FFmpeg ke layar hitam)", variable=self.var_debug).pack(anchor=tk.W, pady=2)
        
        f_cut = ttk.Frame(f_fx)
        f_cut.pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(f_cut, text="✂️ Auto Cut Video", variable=self.var_autocut).pack(side=tk.LEFT)
        ttk.Label(f_cut, text="  |  Setiap:").pack(side=tk.LEFT, padx=(5,0))
        ttk.Entry(f_cut, textvariable=self.var_cut_ivl, width=5).pack(side=tk.LEFT, padx=2)
        ttk.Label(f_cut, text="detik, potong:").pack(side=tk.LEFT)
        ttk.Entry(f_cut, textvariable=self.var_cut_dur, width=5).pack(side=tk.LEFT, padx=2)
        ttk.Label(f_cut, text="detik").pack(side=tk.LEFT)
        
        ttk.Separator(tab2, orient='horizontal').pack(fill=tk.X, pady=5)
        
        # --- FITUR BACKGROUND MODE ---
        f_bg = ttk.LabelFrame(tab2, text="📱 Background Mode (Rekomendasi TikTok 9:16)", padding=10)
        f_bg.pack(fill=tk.X, pady=5)
        
        ttk.Checkbutton(f_bg, text="Aktifkan Background Mode (1080x1920)", variable=self.var_bg_mode).grid(row=0, column=0, columnspan=5, sticky=tk.W, pady=(0,5))
        
        ttk.Label(f_bg, text="Ukuran Video Asli (%):").grid(row=1, column=0, sticky=tk.W)
        ttk.Spinbox(f_bg, from_=10, to=100, textvariable=self.var_bg_scale, width=5).grid(row=1, column=1, sticky=tk.W, padx=5)
        
        ttk.Label(f_bg, text="Mode Warna:").grid(row=1, column=2, sticky=tk.W, padx=(10,5))
        cb_bg = ttk.Combobox(f_bg, textvariable=self.var_bg_type, values=["Smart Mode", "Random", "Manual"], state="readonly", width=12)
        cb_bg.grid(row=1, column=3, sticky=tk.W)
        
        self.btn_color = tk.Button(f_bg, bg=self.var_bg_color.get(), width=3, relief="solid", command=self.pick_color)
        self.btn_color.grid(row=1, column=4, padx=5)
        
        ttk.Separator(tab2, orient='horizontal').pack(fill=tk.X, pady=5)
        
        ttk.Checkbutton(tab2, text="🎞️ Tumpuk Video Layer (Gunakan video background acak)", variable=self.var_en_layer).pack(anchor=tk.W, pady=5)
        self.make_file_row(tab2, "Folder Layer Video:", self.var_layer, True)

        # === TAB 3: INTEGRASI AUTO ===
        tab3 = ttk.Frame(notebook, padding=10)
        notebook.add(tab3, text="🌐 Integrasi Auto")
        ttk.Label(tab3, text="📥 DOWNLOAD INSTAGRAM REELS (Batch Multi-Akun)", font=('', 10, 'bold')).pack(anchor=tk.W, pady=(0,5))
        f_ig = ttk.Frame(tab3)
        f_ig.pack(fill=tk.X)
        
        # UI Diubah agar mengisyaratkan dukungan input multi-akun
        ttk.Label(f_ig, text="Username IG (Pisahkan dgn koma):").pack(side=tk.LEFT, padx=5)
        ttk.Entry(f_ig, textvariable=self.var_ig_user, width=30).pack(side=tk.LEFT, padx=5)
        
        self.btn_ig_dl = ttk.Button(f_ig, text="Download ke Input Folder", command=self.run_ig_download)
        self.btn_ig_dl.pack(side=tk.LEFT, padx=5)
        
        ttk.Separator(tab3, orient='horizontal').pack(fill=tk.X, pady=10)
        ttk.Label(tab3, text="✈️ AUTO TELEGRAM BOT", font=('', 10, 'bold')).pack(anchor=tk.W, pady=(0,5))
        ttk.Checkbutton(tab3, text="Kirim hasil otomatis ke Telegram", variable=self.var_tg).pack(anchor=tk.W, pady=5)
        f_tg = ttk.Frame(tab3)
        f_tg.pack(fill=tk.X)
        ttk.Label(f_tg, text="Bot Token:").grid(row=0, column=0, sticky=tk.W, pady=2)
        ttk.Entry(f_tg, textvariable=self.var_tg_token, width=40).grid(row=0, column=1, padx=5, pady=2)
        ttk.Label(f_tg, text="Chat ID Target:").grid(row=1, column=0, sticky=tk.W, pady=2)
        ttk.Entry(f_tg, textvariable=self.var_tg_chat, width=20).grid(row=1, column=1, sticky=tk.W, padx=5, pady=2)

        self.f_preview = ttk.Frame(paned_top)
        paned_top.add(self.f_preview, weight=2)
        ttk.Label(self.f_preview, text="🖼️ Live Preview", font=('', 10, 'bold')).pack(pady=(5, 0))
        self.lbl_image = tk.Label(self.f_preview, text="Tidak ada preview.\nKlik tombol di bawah.", bg="#1e1e1e", fg="gray")
        self.lbl_image.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)
        
        f_prev_btns = ttk.Frame(self.f_preview)
        f_prev_btns.pack(pady=5)
        
        self.btn_refresh_prev = ttk.Button(f_prev_btns, text="🔄 Refresh Preview", command=self.update_live_preview)
        self.btn_refresh_prev.pack(side=tk.LEFT, padx=5)
        self.btn_open_prev = ttk.Button(f_prev_btns, text="🔍 Buka Eksternal", command=self.open_external_preview)
        self.btn_open_prev.pack(side=tk.LEFT, padx=5)

        f_bottom = ttk.Frame(self)
        f_bottom.pack(fill=tk.BOTH, expand=False)
        self.console_text = tk.Text(f_bottom, height=8, bg="black", fg="white", state='disabled')
        self.console_text.pack(fill=tk.BOTH, expand=True, pady=5)
        self.progress = ttk.Progressbar(f_bottom, orient="horizontal", mode="determinate")
        self.progress.pack(fill=tk.X, pady=5)
        
        f_actions = ttk.Frame(f_bottom)
        f_actions.pack(fill=tk.X)
        
        self.btn_stop = tk.Button(f_actions, text="🛑 FORCE STOP", bg="#ff4c4c", fg="white", font=('', 10, 'bold'), command=self.trigger_force_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=5, ipadx=10, ipady=3)
        
        self.btn_start = tk.Button(f_actions, text="🚀 MULAI RENDER BATCH", bg="#4caf50", fg="white", font=('', 10, 'bold'), command=self.run_render)
        self.btn_start.pack(side=tk.RIGHT, padx=5, ipadx=10, ipady=3)

    def pick_color(self):
        color = colorchooser.askcolor(title="Pilih Warna Background", initialcolor=self.var_bg_color.get())
        if color[1]:
            self.var_bg_color.set(color[1])
            self.btn_color.config(bg=color[1])
            self.var_bg_type.set("Manual") # Otomatis set ke Manual jika memilih warna

    def make_file_row(self, parent, label_text, str_var, is_dir):
        f = ttk.Frame(parent)
        f.pack(fill=tk.X, pady=2)
        ttk.Label(f, text=label_text, width=20).pack(side=tk.LEFT)
        ttk.Entry(f, textvariable=str_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        def browse():
            if is_dir: res = filedialog.askdirectory(initialdir=str_var.get())
            else: res = filedialog.askopenfilename(initialdir=os.path.dirname(str_var.get()))
            if res: str_var.set(res)
        ttk.Button(f, text="Browse", command=browse).pack(side=tk.LEFT)

    def update_args_from_ui(self):
        self.args.input = self.var_input.get()
        self.args.watermark = self.var_wm.get()
        self.args.output = self.var_output.get()
        self.args.layer_dir = self.var_layer.get()
        self.args.pos = self.var_pos.get()
        self.args.padx = int(self.var_padx.get() or 0)
        self.args.pady = int(self.var_pady.get() or 0)
        self.args.ratio = float(self.var_ratio.get() or 0.18)
        
        try:
            self.args.workers = int(self.var_workers.get() or 1)
            if self.args.workers < 1: self.args.workers = 1
        except ValueError:
            self.args.workers = max(1, (os.cpu_count() or 4) // 4)
            
        try:
            self.args.wm_opacity = int(self.var_wm_opacity.get() or 100)
            if self.args.wm_opacity < 0: self.args.wm_opacity = 0
            if self.args.wm_opacity > 100: self.args.wm_opacity = 100
        except ValueError:
            self.args.wm_opacity = 100
            
        self.args.enable_mirror = self.var_mirror.get()
        self.args.auto_concat = self.var_auto_concat.get()
        self.args.one_minute = self.var_1m.get()
        self.args.enable_layer = self.var_en_layer.get()
        self.args.enable_fx = self.var_fx.get()
        self.args.enable_afx = self.var_afx.get()
        self.args.enable_autocut = self.var_autocut.get()
        self.args.debug_mode = self.var_debug.get()
        
        # Ambil pengaturan Background Mode
        self.args.bg_mode = self.var_bg_mode.get()
        self.args.bg_type = self.var_bg_type.get()
        self.args.bg_color = self.var_bg_color.get()
        try:
            self.args.bg_scale = int(self.var_bg_scale.get() or 80)
            if self.args.bg_scale < 10: self.args.bg_scale = 10
            if self.args.bg_scale > 100: self.args.bg_scale = 100
        except ValueError:
            self.args.bg_scale = 80
            
        self.args.enable_tg = self.var_tg.get()
        self.args.tg_token = self.var_tg_token.get()
        self.args.tg_chat_id = self.var_tg_chat.get()
        
        try:
            self.args.cut_interval = float(self.var_cut_ivl.get() or 5.0)
            self.args.cut_duration = float(self.var_cut_dur.get() or 1.0)
        except ValueError:
            self.args.cut_interval = 5.0; self.args.cut_duration = 1.0

    def get_valid_files(self, input_dir):
        p = Path(input_dir)
        if not p.exists(): return []
        return [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS]

    def _generate_preview_file(self):
        wm_path = Path(self.args.watermark)
        if not wm_path.exists():
            return None, "File Watermark tidak ditemukan!"
            
        files = self.get_valid_files(self.args.input)
        if not files:
            return None, "Tidak ada video di folder input!"
            
        out_file = Path("preview_watermark.jpg")
        try:
            wm_w0, wm_h0, _, _ = probe_media_info(wm_path)
            vw, vh, _, _ = probe_media_info(files[0])
            
            # Sesuaikan Canvas dengan Background Mode untuk Preview
            canvas_w, canvas_h = (1080, 1920) if self.args.bg_mode else (vw, vh)
            canvas_w = (canvas_w // 2) * 2
            canvas_h = (canvas_h // 2) * 2
            
            bg_color_hex = "#000000"
            if self.args.bg_mode:
                if self.args.bg_type == "Manual": bg_color_hex = self.args.bg_color
                elif self.args.bg_type == "Random": bg_color_hex = f"#{random.randint(0, 0xFFFFFF):06x}"
                else: bg_color_hex = get_dominant_color(files[0])
            
            wm_h_target = int(canvas_h * self.args.ratio)
            wm_w_scaled, wm_h_scaled = compute_scaled_wm_size(wm_w0, wm_h0, wm_h_target)
            x, y = calculate_position(self.args, canvas_w, canvas_h, wm_w_scaled, wm_h_scaled)
            wm_h_target = wm_h_target if wm_h_target % 2 == 0 else wm_h_target + 1

            # Kompilasi String Filter Untuk Preview Frame
            bg_vf = ""
            stock_out = "[0:v]"
            hflip_filter = "hflip," if getattr(self.args, 'enable_mirror', False) else ""
            wm_op = getattr(self.args, 'wm_opacity', 100) / 100.0
            
            if self.args.bg_mode:
                vid_w = int(canvas_w * (self.args.bg_scale / 100.0))
                vid_w = (vid_w // 2) * 2
                bg_vf += f"color=c={bg_color_hex}:s={canvas_w}x{canvas_h}[bg_color];"
                bg_vf += f"{stock_out}{hflip_filter}scale={vid_w}:-2[vid_scaled];"
                bg_vf += f"[bg_color][vid_scaled]overlay=(W-w)/2:(H-h)/2:shortest=1[composited];"
                stock_out = "[composited]"
            else:
                if getattr(self.args, 'enable_mirror', False):
                    bg_vf += f"{stock_out}hflip[composited];"
                    stock_out = "[composited]"

            vf = f"{bg_vf}[1:v]format=rgba,scale=-1:{wm_h_target},colorchannelmixer=aa={wm_op}[wm];{stock_out}[wm]overlay=x={x}:y={y},format=yuv420p"
            
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "00:00:00.1", "-i", str(files[0]), "-i", str(wm_path), "-filter_complex", vf, "-vframes", "1", "-q:v", "2", str(out_file)]
            subprocess.run(cmd, check=True)
            return out_file, None
        except Exception as e:
            return None, str(e)

    def update_live_preview(self):
        self.update_args_from_ui()
        self.save_config()

        if not HAS_PIL:
            messagebox.showwarning("Modul Hilang", "Silakan install modul 'Pillow' untuk menggunakan fitur Live Preview.\n\npip install Pillow")
            return
            
        def task():
            self.btn_refresh_prev.config(state=tk.DISABLED)
            self.lbl_image.configure(text="Sedang memuat...\nMohon tunggu.", image="")
            out_file, err = self._generate_preview_file()
            if err:
                print(f"❌ Error preview: {err}")
                self.lbl_image.configure(text=f"Gagal memuat preview:\n{err}")
            elif out_file and out_file.exists():
                self.after(0, self._render_image_on_ui, out_file)
            self.btn_refresh_prev.config(state=tk.NORMAL)

        threading.Thread(target=task, daemon=True).start()

    def _render_image_on_ui(self, img_path):
        try:
            img = Image.open(img_path)
            frame_w = self.f_preview.winfo_width() - 20
            frame_h = self.f_preview.winfo_height() - 80 
            if frame_w < 10 or frame_h < 10:
                frame_w, frame_h = 350, 300
                
            resample_filter = getattr(Image, 'Resampling', Image).LANCZOS
            img.thumbnail((frame_w, frame_h), resample_filter)
            
            self.preview_photo = ImageTk.PhotoImage(img)
            self.lbl_image.configure(image=self.preview_photo, text="")
        except Exception as e:
            print(f"❌ Gagal render UI preview: {e}")

    def open_external_preview(self):
        self.update_args_from_ui()
        self.save_config()
        
        def task():
            self.btn_open_prev.config(state=tk.DISABLED)
            out_file, err = self._generate_preview_file()
            if err: print(f"❌ Error preview eksternal: {err}")
            elif out_file and out_file.exists():
                if sys.platform == "win32": os.startfile(out_file)
                elif sys.platform == "darwin": subprocess.call(["open", out_file])
                else: subprocess.call(["xdg-open", out_file])
            self.btn_open_prev.config(state=tk.NORMAL)

        threading.Thread(target=task, daemon=True).start()

    def trigger_force_stop(self):
        print("\n🛑 MENERIMA PERINTAH FORCE STOP... MENGHENTIKAN PROSES!")
        self.stop_event.set()
        
        with self.process_lock:
            for p in self.active_processes:
                try:
                    p.terminate()
                except Exception:
                    pass
            self.active_processes.clear()
            
        self.btn_stop.config(state=tk.DISABLED)
        self.btn_start.config(state=tk.NORMAL)
        self.btn_ig_dl.config(state=tk.NORMAL)

    def run_ig_download(self):
        raw_users = self.var_ig_user.get().strip()
        if not raw_users:
            messagebox.showwarning("Peringatan", "Isi Username IG terlebih dahulu!")
            return
            
        # Memisahkan string berdasarkan koma dan membersihkan spasi
        usernames = [u.strip() for u in raw_users.split(',') if u.strip()]
        if not usernames:
            return

        def task():
            self.btn_start.config(state=tk.DISABLED)
            self.btn_ig_dl.config(state=tk.DISABLED)
            self.btn_stop.config(state=tk.NORMAL)
            self.stop_event.clear()
            
            # Jika user memasukkan lebih dari 1 akun, simpan di folder batch
            if len(usernames) == 1:
                out_dir = Path(f"ig_videos_{usernames[0]}")
            else:
                out_dir = Path("ig_videos_batch_multi")
                
            downloaded_count = download_instagram_videos(usernames, out_dir, self.stop_event)
            
            if not self.stop_event.is_set() and downloaded_count > 0:
                self.var_input.set(str(out_dir))
                print("💡 Folder input otomatis diubah ke folder hasil download IG.")
                self.save_config()
                
            self.btn_start.config(state=tk.NORMAL)
            self.btn_ig_dl.config(state=tk.NORMAL)
            self.btn_stop.config(state=tk.DISABLED)

        threading.Thread(target=task, daemon=True).start()

    def run_render(self):
        self.update_args_from_ui()
        self.save_config()
        
        wm_path = Path(self.args.watermark)
        in_path = Path(self.args.input)
        out_path = Path(self.args.output)
        
        if not wm_path.exists():
            messagebox.showerror("Error", "File Watermark tidak ditemukan!")
            return
            
        files = self.get_valid_files(in_path)
        if not files:
            messagebox.showerror("Error", "Tidak ada video di folder input!")
            return
            
        out_path.mkdir(parents=True, exist_ok=True)
        
        existing_files = []
        pending_files = []
        
        for f in files:
            out_file = out_path / f.name
            if out_file.exists() and out_file.stat().st_size > 0:
                existing_files.append(f)
            else:
                pending_files.append(f)
                
        files_to_process = files
        skipped_count = 0
        
        if existing_files:
            if len(existing_files) == len(files):
                ans = messagebox.askyesno(
                    "Sudah Selesai", 
                    f"Semua {len(files)} video sudah berhasil diproses dan ada di folder output.\n\nApakah Anda ingin merender ulang semuanya (Overwrite)?"
                )
                if not ans:
                    return
            else:
                ans = messagebox.askyesnocancel(
                    "Resume Proses",
                    f"Ditemukan {len(existing_files)} video yang sudah diproses dari total {len(files)} video.\n\n"
                    "• YES = Lanjutkan (Skip video yang sudah ada)\n"
                    "• NO = Render ulang semua dari awal (Overwrite)\n"
                    "• CANCEL = Batal"
                )
                if ans is True: # User pilih YES
                    files_to_process = pending_files
                    skipped_count = len(existing_files)
                elif ans is False: # User pilih NO
                    files_to_process = files
                else: # User pilih Cancel
                    return
                    
        if not files_to_process:
            return
        
        layer_files = []
        if getattr(self.args, 'enable_layer', False):
            ldir = Path(self.args.layer_dir)
            if ldir.exists():
                layer_files = [f for f in ldir.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS]

        def task():
            self.btn_start.config(state=tk.DISABLED)
            self.btn_ig_dl.config(state=tk.DISABLED)
            self.btn_stop.config(state=tk.NORMAL)
            self.stop_event.clear()
            
            print("\n" + "="*40)
            print("🚀 MEMULAI BATCH RENDER")
            print(f"Total Video Input : {len(files)}")
            if skipped_count > 0:
                print(f"⏭️  Di-skip (Selesai): {skipped_count} video")
                print(f"⏳ Sisa diproses   : {len(files_to_process)} video")
            print("="*40)
            
            self.progress['maximum'] = len(files_to_process)
            self.progress['value'] = 0
            ok, fail = 0, 0
            
            wm_w0, wm_h0, _, _ = probe_media_info(wm_path)
            wm_size = (wm_w0, wm_h0)
            
            tg_executor = ThreadPoolExecutor(max_workers=2) if self.args.enable_tg else None
            
            with ThreadPoolExecutor(max_workers=self.args.workers) as ex:
                futures = {ex.submit(process_one, self.args, f, all_files=files, wm_size=wm_size, layer_files=layer_files, stop_event=self.stop_event, active_procs=self.active_processes, proc_lock=self.process_lock): f for f in files_to_process}
                
                for fut in as_completed(futures):
                    if self.stop_event.is_set():
                        continue 
                        
                    name, success, err = fut.result()
                    if success:
                        ok += 1
                        print(f"✅ Rendered: {name}")
                        if tg_executor and self.args.tg_token and self.args.tg_chat_id:
                            tg_executor.submit(send_to_telegram, self.args.tg_token, self.args.tg_chat_id, out_path / name)
                    else:
                        fail += 1
                        print(f"❌ Failed ({name}): {err}")
                        
                    self.progress['value'] += 1
            
            if self.stop_event.is_set():
                print("\n🛑 PROSES DIBATALKAN OLEH USER.")
                print("💡 Pro-tip: Anda bisa klik 'Mulai Render Batch' lagi nanti untuk melanjutkan (Resume).")
            else:
                if tg_executor:
                    print("⏳ Menunggu proses upload Telegram selesai...")
                    tg_executor.shutdown(wait=True)
                print("\n🎉 SEMUA PROSES SELESAI!")
                total_sukses = ok + skipped_count
                print(f"Total Sukses: {total_sukses}/{len(files)} | Gagal: {fail}")
                
            self.btn_start.config(state=tk.NORMAL)
            self.btn_ig_dl.config(state=tk.NORMAL)
            self.btn_stop.config(state=tk.DISABLED)

        threading.Thread(target=task, daemon=True).start()

if __name__ == "__main__":
    app = WatermarkerApp()
    app.mainloop()