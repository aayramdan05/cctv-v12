import os
# Batasi thread CPU library C-runtime (OpenMP / BLAS / MKL) agar worker AI tidak memicu ratusan thread
os.environ['OMP_NUM_THREADS'] = '1'
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['MKL_NUM_THREADS'] = '1'
os.environ['VECLIB_MAXIMUM_THREADS'] = '1'
os.environ['NUMEXPR_NUM_THREADS'] = '1'

import sys
import time
import subprocess
import psycopg2
import psycopg2.extensions
import yaml
import requests
import select
import glob
import threading
import queue
from datetime import datetime, timedelta
from dotenv import load_dotenv
import builtins
import random
try:
    import fcntl
except ImportError:
    fcntl = None

# Pastikan folder scripts ini terbaca di sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# Global dictionary untuk menyimpan nama kamera berdasarkan ID
camera_names = {}
thread_lock = threading.Lock()
active_threads = {}    # cam_id -> (Thread, Event)
active_processes = {}  # cam_id -> Popen

# Load Environment Variables dari file .env
load_dotenv('/home/aay/cctv-scripts/.env')

DB_HOST = os.getenv('DB_HOST')
DB_PORT = os.getenv('DB_PORT')
DB_NAME = os.getenv('DB_DATABASE')
DB_USER = os.getenv('DB_USERNAME')
DB_PASS = os.getenv('DB_PASSWORD')

NODE_IP = os.getenv('SERVER_RECORDER_IP')
RETENTION_DAYS = int(os.getenv('RETENTION_DAYS', 2))
RECORD_DURATION = 900  # 15 menit per chunk file mp4
CHECK_INTERVAL = 30    # Jeda pengecekan update dari database (detik)

GO2RTC_CONFIG_PATH = os.getenv('GO2RTC_CONFIG_PATH', '/home/aay/go2rtc.yaml')
STORAGE_BASE_PATH = os.getenv('RECORDINGS_PATH', '/var/www/html/storage/recordings')

MASTER_URL = os.getenv('MASTER_URL', f"http://{DB_HOST}")
SYNC_TOKEN = os.getenv('SYNC_TOKEN', 'secret_unpad_cctv_2026') # Harus sama dengan di Master

# Arsitektur Terisolasi: AI Video Analytics kini berjalan sebagai daemon mandiri (cctv-ai.service)
# agar proses perekaman 42 kamera FFmpeg 100% aman dan tidak terganggu.
# Default di dalam sync_node dimatikan agar hemat CPU dan RAM.
ENABLE_AI_ANALYSIS = os.getenv('ENABLE_AI_INTERNAL', 'false').lower() in ('true', '1', 'yes')
AI_SAMPLE_FPS = float(os.getenv('AI_SAMPLE_FPS', '1.0'))
AI_MOTION_FILTER = os.getenv('AI_MOTION_FILTER', 'true').lower() in ('true', '1', 'yes')
AI_MOTION_THRESH = float(os.getenv('AI_MOTION_THRESH', '0.003'))
AI_MOTION_AREA = int(os.getenv('AI_MOTION_AREA', '150'))
AI_CONFIDENCE = float(os.getenv('AI_CONFIDENCE', '0.25'))
AI_IMGSZ = int(os.getenv('AI_IMGSZ', '480'))
AI_WORKERS_COUNT = int(os.getenv('AI_WORKERS', '1'))
AI_OLLAMA_URL = os.getenv('OLLAMA_URL', 'http://127.0.0.1:11434')

# Inisialisasi Antrean Thread-Safe untuk AI (Kapasitas hingga 300 rekaman)
ai_queue = queue.Queue(maxsize=300) if ENABLE_AI_ANALYSIS else None

def get_db_connection():
    """Membuat koneksi ke database Master dengan Autocommit (Anti-Zombie)"""
    try:
        conn = psycopg2.connect(
            host=DB_HOST, port=DB_PORT, dbname=DB_NAME, user=DB_USER, password=DB_PASS
        )
        conn.autocommit = True
        return conn
    except Exception as e:
        print(f"❌ Database Connection Error: {e}")
        return None

def auto_cleanup():
    """Worker background untuk menghapus file dan record lama"""
    while True:
        conn = get_db_connection()
        current_retention = 7 # Default fallback
        
        if conn:
            try:
                cur = conn.cursor()
                # 1. Ambil ID Server dan Batas Retensi dari Database Master
                cur.execute("SELECT id, retention_days FROM servers WHERE ip_address = %s", (NODE_IP,))
                server_row = cur.fetchone()
                
                if server_row:
                    server_id = server_row[0]
                    current_retention = server_row[1] or 7
                    
                    print(f"🧹 Memulai Auto-Cleanup (Batas Dashboard: {current_retention} hari)...")
                                    # Normalisasi cutoff ke date object (midnight) agar sinkron antara DB dan file fisik
                    cutoff_date = (datetime.now() - timedelta(days=current_retention)).date()
                    cutoff_date_str = cutoff_date.strftime('%Y-%m-%d')
 
                    # 2. Hapus dari Database (Hanya CCTV milik Server ini)
                    cur.execute("""
                        DELETE FROM recordings 
                        WHERE date < %s AND cctv_id IN (
                            SELECT id FROM cctvs WHERE server_id = %s
                        )
                    """, (cutoff_date_str, server_id))
                    print(f"🗑️ Membersihkan data database sebelum {cutoff_date_str}.")
                
                cur.close()
            except Exception as e:
                print(f"❌ Error Auto-Cleanup Database: {e}")
            finally:
                conn.close()

        # 3. Hapus Folder Fisik di Harddisk Node (Gunakan current_retention terbaru)
        try:
            cutoff_date = (datetime.now() - timedelta(days=current_retention)).date()
            if os.path.exists(STORAGE_BASE_PATH):
                folders = glob.glob(f"{STORAGE_BASE_PATH}/*")
                for folder in folders:
                    if os.path.isdir(folder):
                        folder_name = os.path.basename(folder)
                        try:
                            # Bandingkan objek date untuk menghindari bias jam/menit/detik
                            folder_date = datetime.strptime(folder_name, '%Y-%m-%d').date()
                            if folder_date < cutoff_date:
                                subprocess.run(['rm', '-rf', folder])
                                print(f"🗑️ Folder rekaman usang terhapus: {folder_name}")
                        except ValueError:
                            pass
        except Exception as e:
            print(f"❌ Error Auto-Cleanup Folder: {e}")

        # Tidur 6 jam sebelum mengecek lagi
        time.sleep(6 * 3600)

def sync_go2rtc_config_from_db():
    """Menarik konfigurasi kamera dari API Master (DIPROTEKSI) dan mengupdate go2rtc.yaml"""
    try:
        import requests
        # Panggil API Master dengan Token Keamanan
        api_url = f"{MASTER_URL}/api/node-config?ip={NODE_IP}&token={SYNC_TOKEN}"
        response = requests.get(api_url, timeout=10)
        
        if response.status_code != 200:
            print(f"❌ Gagal ambil config dari API: {response.status_code}")
            return None

        data = response.json()
        streams_from_api = data.get('streams', {})
        cameras_list = data.get('cameras_list', [])

        # DEBUG: Lihat daftar stream yang masuk
        print(f"📡 [DEBUG] Streams received from Master: {list(streams_from_api.keys())}", flush=True)

        # Simpan kode kamera untuk keperluan log agar lebih mudah dibaca (e.g. [CAM.LOBBY.01])
        for cam in cameras_list:
            camera_names[cam['id']] = cam.get('kode_cctv', f"ID_{cam['id']}")

        if not streams_from_api:
            print(f"⚠️ Tidak ada kamera yang ditugaskan untuk Node IP: {NODE_IP}")
            return []

        # Susun struktur YAML untuk go2rtc (pertahankan api listen 127.0.0.1:1984)
        new_config = {
            'api': {'listen': '127.0.0.1:1984', 'origin': '*'},
            'streams': streams_from_api,
            'rtsp': {'listen': ':8554'}
        }
        
        # Cek apakah config berubah sebelum menulis (efisiensi)
        current_config = {}
        if os.path.exists(GO2RTC_CONFIG_PATH):
            with open(GO2RTC_CONFIG_PATH, 'r') as f:
                try:
                    current_config = yaml.safe_load(f) or {}
                except:
                    pass

        if new_config != current_config:
            print(f"🔄 Perubahan terdeteksi! Mengupdate {GO2RTC_CONFIG_PATH}...")
            with open(GO2RTC_CONFIG_PATH, 'w') as f:
                yaml.dump(new_config, f, default_flow_style=False)
            
            # Hot-reload per stream via Go2RTC API agar kamera lain tidak terputus!
            reloaded = False
            try:
                old_streams = current_config.get('streams') or {}
                # Pastikan Go2RTC API hidup
                check_r = requests.get("http://127.0.0.1:1984/api/streams", timeout=3)
                if check_r.status_code == 200:
                    # Hapus stream yang sudah tidak ada
                    for s_name in set(old_streams.keys()) - set(streams_from_api.keys()):
                        requests.delete("http://127.0.0.1:1984/api/streams", params={'src': s_name}, timeout=3)
                    # Tambah atau update stream yang baru/berubah
                    for s_name, s_sources in streams_from_api.items():
                        if old_streams.get(s_name) != s_sources:
                            src_val = s_sources[0] if isinstance(s_sources, list) and s_sources else s_sources
                            requests.put("http://127.0.0.1:1984/api/streams", params={'name': s_name, 'src': src_val}, timeout=3)
                    reloaded = True
                    print("✅ Go2RTC Streams Hot-Reloaded via API (tanpa restart service).", flush=True)
            except Exception as e:
                print(f"⚠️ API Hot-Reload gagal: {e}", flush=True)

            # FALLBACK: Restart hanya jika Go2RTC API benar-benar tidak bisa dihubungi
            if not reloaded:
                print("⚙️ Melakukan Fallback: Restarting go2rtc service...", flush=True)
                subprocess.run(['sudo', 'systemctl', 'restart', 'go2rtc'])
                print("✅ Go2RTC Service Restarted.", flush=True)

        return cameras_list

    except Exception as e:
        print(f"❌ Error Sync Config from API: {e}")
        return None

def ai_queue_worker(worker_id=1):
    """
    Worker background paralel (FIFO) untuk AI Video Analytics (YOLO + Motion Filter).
    Berjalan dengan prioritas CPU rendah (nice 15) agar tidak mengganggu FFmpeg dan Go2RTC.
    """
    if not ENABLE_AI_ANALYSIS or ai_queue is None:
        return

    # Set prioritas proses AI lebih rendah di Linux Kernel (nice 15)
    try:
        os.nice(15)
        print(f"🧠 [AI WORKER #{worker_id}] Prioritas CPU diset ke nice 15 (background task).", flush=True)
    except Exception:
        pass

    try:
        from ai_analyzer import CctvAiAnalyzer
        print(f"🧠 [AI WORKER #{worker_id}] Menginisialisasi CctvAiAnalyzer (Master: {MASTER_URL})...", flush=True)
        analyzer = CctvAiAnalyzer(
            model_weight='yolov8n.pt',
            master_url=MASTER_URL,
            ollama_url=AI_OLLAMA_URL
        )
        print(f"🧠 [AI WORKER #{worker_id}] AI Analysis Engine Siap! Menunggu rekaman selesai...", flush=True)
    except Exception as e:
        print(f"❌ [AI WORKER #{worker_id}] Gagal menginisialisasi AI Engine: {e}", flush=True)
        return

    while True:
        try:
            cam_id, video_path = ai_queue.get()
            cam_label = camera_names.get(cam_id, f"ID_{cam_id}")

            if not os.path.exists(video_path):
                print(f"⚠️ [AI WORKER #{worker_id}] File rekaman tidak ditemukan: {video_path}", flush=True)
                ai_queue.task_done()
                continue

            # Abaikan jika ukuran file terlalu kecil (misal rekaman korup / 0 byte)
            if os.path.getsize(video_path) < 1024:
                print(f"⚠️ [AI WORKER #{worker_id}] File rekaman terlalu kecil/rusak (<1KB): {video_path}", flush=True)
                ai_queue.task_done()
                continue

            print(f"🧠 [AI WORKER #{worker_id}] Memulai analisa video {cam_label} ({os.path.basename(video_path)}). Sisa antrean: {ai_queue.qsize()}", flush=True)
            start_t = time.time()

            events = analyzer.process_video(
                video_source=video_path,
                sample_fps=AI_SAMPLE_FPS,
                conf_threshold=AI_CONFIDENCE,
                use_motion_filter=AI_MOTION_FILTER,
                min_motion_ratio=AI_MOTION_THRESH,
                cctv_id=cam_id,
                imgsz=AI_IMGSZ,
                min_contour_area=AI_MOTION_AREA
            )

            dur = time.time() - start_t
            print(f"✅ [AI WORKER #{worker_id}] Selesai analisa {cam_label} dalam {dur:.1f} detik. Total {len(events)} event dicatat.", flush=True)

            ai_queue.task_done()
            time.sleep(1.0)  # Beri istirahat CPU 1 detik sebelum mengambil video berikutnya di antrean
        except Exception as e:
            print(f"❌ [AI WORKER #{worker_id}] Error pada proses analisa video: {e}", flush=True)
            try:
                ai_queue.task_done()
            except Exception:
                pass
            time.sleep(2)

def terminate_process_safely(proc, cam_label="CAM"):
    """Menghentikan proses FFmpeg secara aman (SIGTERM lalu SIGKILL jika macet)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            print(f"💀 [{cam_label}] Proses FFmpeg dihentikan.", flush=True)
    except Exception:
        pass

def record_worker(cam_id, stream_url, stop_event):
    """Worker rekaman individu per kamera (Fragmented MP4 with AAC audio)"""
    # 🕒 Jeda acak (0.5-15 detik) untuk mencegah "Connection Spike" saat start up
    if stop_event.wait(random.uniform(0.5, 15.0)):
        return
    print(f"🔴 Thread auto-recording Kamera {cam_id} dimulai.", flush=True)
    
    is_first_chunk = True
    
    while not stop_event.is_set():
        # Update nama label setiap loop agar sinkron dengan Master
        cam_label = camera_names.get(cam_id, f"ID_{cam_id}")

        try:
            # Tambahkan delay kecil acak sebelum chunk berikutnya agar 300+ kamera tidak sinkron sempurna
            if not is_first_chunk:
                if stop_event.wait(random.uniform(0.1, 3.0)):
                    break

            now = datetime.now()
            next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            seconds_until_midnight = int((next_midnight - now).total_seconds())

            # Jika tersisa < 3 detik menuju tengah malam, tunggu pergantian hari agar langsung mulai di 00:00
            if seconds_until_midnight < 3:
                if stop_event.wait(seconds_until_midnight + 0.2):
                    break
                now = datetime.now()
                next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                seconds_until_midnight = int((next_midnight - now).total_seconds())

            date_folder = now.strftime('%Y-%m-%d')
            folder_path = f"{STORAGE_BASE_PATH}/{date_folder}"
            os.makedirs(folder_path, exist_ok=True)
            
            # Format: cam_3_2026-05-11_11-45-02.mp4 (Sesuai kemauan Dashboard Master)
            final_filename = f"cam_{cam_id}_{now.strftime('%Y-%m-%d_%H-%M-%S')}.mp4"
            final_path = f"{folder_path}/{final_filename}"
            
            # STAGGERING LOGIC: Potong durasi chunk pertama secara acak agar 300 kamera tidak selesai bersamaan
            current_duration = RECORD_DURATION
            if is_first_chunk:
                current_duration = random.randint(10, RECORD_DURATION - 10)
                is_first_chunk = False

            # Batasi durasi agar tidak melewati 00:00 (ganti hari), sehingga hari baru selalu mulai dari 00:00
            if current_duration > seconds_until_midnight:
                current_duration = seconds_until_midnight
            
            # 🎬 DAFTARKAN AWAL KE DATABASE (Agar muncul di dashboard Playback seketika)
            # Hitung detik sejak tengah malam (Agar timeline Dashboard benar)
            start_time = (now.hour * 3600) + (now.minute * 60) + now.second
            now_str = now.strftime('%Y-%m-%d %H:%M:%S')
            try:
                conn = get_db_connection()
                if conn:
                    cur = conn.cursor()
                    # DEBUG SQL
                    print(f"🛠️ [SQL DEBUG] Inserting: {cam_id}, {date_folder}, {final_filename}, {start_time}, {current_duration}s", flush=True)
                    
                    cur.execute("""
                        INSERT INTO recordings (cctv_id, date, filename, start_time, duration, size_mb, created_at, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                    """, (cam_id, date_folder, final_filename, start_time, current_duration, 0, now_str, now_str))
                    conn.commit()
                    cur.close()
                    conn.close()
                    print(f"📡 [{cam_label}] Rekaman terdaftar di Master: {final_filename}", flush=True)
            except psycopg2.errors.ForeignKeyViolation:
                print(f"❌ [{cam_label}] Kamera sudah tidak ada di Database Master. Mematikan thread...", flush=True)
                stop_event.set()
                break
            except Exception as e:
                print(f"⚠️ [{cam_label}] Gagal pendaftaran awal: {e}", flush=True)

            if stop_event.is_set():
                break

            # 🎥 MULAI REKAMAN (Standard MP4 tanpa +faststart)
            # Python p.wait(timeout=current_duration + 30) menjaga agar FFmpeg tidak hang selamanya saat jaringan putus
            ffmpeg_cmd = [
                'ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
                '-rtsp_transport', 'tcp',
                '-i', stream_url,
                '-c:v', 'copy', '-c:a', 'aac', '-map', '0',
                '-f', 'mp4',
                '-t', str(current_duration),
                final_path
            ]
            
            p = subprocess.Popen(ffmpeg_cmd)
            with thread_lock:
                active_processes[cam_id] = p

            try:
                p.wait(timeout=current_duration + 30)
            except subprocess.TimeoutExpired:
                print(f"⏰ [{cam_label}] FFmpeg timeout melebihi {current_duration + 30}s, menghentikan paksa...", flush=True)
                terminate_process_safely(p, cam_label)
            finally:
                with thread_lock:
                    if active_processes.get(cam_id) is p:
                        active_processes.pop(cam_id, None)

            if stop_event.is_set():
                print(f"👋 [{cam_label}] Thread dihentikan (Sinyal STOP diterima).", flush=True)
                break
            
            # Proteksi: Jika FFmpeg mati terlalu cepat (error), beri jeda acak agar tidak spam DB dan NFS (mencegah Thundering Herd)
            if (datetime.now() - now).total_seconds() < 10:
                retry_delay = random.uniform(10.0, 45.0)
                print(f"⚠️ [CAM {cam_id}] Rekaman terhenti terlalu cepat. Jeda acak {retry_delay:.1f} detik...", flush=True)
                if stop_event.wait(retry_delay):
                    break
                continue

            # 🏁 UPDATE DATABASE SAAT SELESAI
            if os.path.exists(final_path):
                file_size_mb = round(os.path.getsize(final_path) / (1024 * 1024), 2)
                try:
                    conn = get_db_connection()
                    if conn:
                        cur = conn.cursor()
                        cur.execute("""
                            UPDATE recordings 
                            SET size_mb = %s, updated_at = %s 
                            WHERE cctv_id = %s AND filename = %s
                        """, (file_size_mb, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), cam_id, final_filename))
                        conn.commit()
                        cur.close()
                        conn.close()
                        print(f"🎬 [{cam_label}] Rekaman selesai & diperbarui: {final_filename} ({file_size_mb} MB)", flush=True)
                except Exception as e:
                    print(f"❌ [{cam_label}] Gagal update hasil ke DB: {e}", flush=True)

                # 🧠 Masukkan rekaman baru ke antrean AI Analytics jika diaktifkan
                if ENABLE_AI_ANALYSIS and ai_queue is not None:
                    try:
                        ai_queue.put_nowait((cam_id, final_path))
                        print(f"🧠 [{cam_label}] Rekaman masuk antrean AI (Antrean: {ai_queue.qsize()})", flush=True)
                    except queue.Full:
                        print(f"⚠️ [{cam_label}] Antrean AI penuh, melewati analisa video ini", flush=True)
            
        except Exception as e:
            print(f"❌ [{cam_label}] Worker Error: {e}", flush=True)
            if stop_event.wait(10):
                break

if __name__ == '__main__':
    # Cegah instance ganda sync_node.py berjalan bersamaan
    lock_file = None
    if fcntl is not None:
        lock_file = open('/tmp/cctv_sync_node.lock', 'w')
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("❌ sync_node.py sudah berjalan di proses lain! Keluar untuk mencegah thread ganda.", flush=True)
            sys.exit(1)

    print(f"🚀 CCTV Node Agent Started (Node IP: {NODE_IP})", flush=True)
    print(f"📡 DEBUG: Mengambil config pertama kali...", flush=True)

    # 1. Jalankan sinkronisasi pertama kali saat startup
    try:
        cameras = sync_go2rtc_config_from_db()
        if cameras is None:
            print("⚠️ DEBUG: Gagal ambil config awal (Master tidak terjangkau). Tetap lanjut ke listener...", flush=True)
            cameras = []
        else:
            print(f"✅ DEBUG: Config awal berhasil diambil. Total {len(cameras)} kamera.", flush=True)
    except Exception as e:
        print(f"⚠️ DEBUG: Gagal ambil config awal: {e}. Tetap lanjut ke listener...", flush=True)
        cameras = []
    
    # 2. Jalankan Auto-Cleanup di background
    print(f"📡 DEBUG: Memulai thread Auto-Cleanup...", flush=True)
    threading.Thread(target=auto_cleanup, daemon=True).start()
    
    # 2b. Jalankan AI Analysis Worker Paralel jika diaktifkan di .env
    if ENABLE_AI_ANALYSIS and ai_queue is not None:
        print(f"🧠 DEBUG: Memulai {AI_WORKERS_COUNT} worker threads AI Video Analytics paralel...", flush=True)
        for w_id in range(1, AI_WORKERS_COUNT + 1):
            threading.Thread(target=ai_queue_worker, args=(w_id,), daemon=True).start()
    
    def manage_recording_threads(cameras_list):
        if cameras_list is None:
            print("⚠️ Daftar kamera tidak valid (API error), mempertahankan thread perekaman yang sedang berjalan.", flush=True)
            return

        current_cam_ids = [cam['id'] for cam in cameras_list]
        stopped_count = 0
        started_count = 0

        with thread_lock:
            # A. Matikan thread untuk kamera yang sudah tidak ada di list Node ini
            for cam_id in list(active_threads.keys()):
                if cam_id not in current_cam_ids:
                    cam_label = camera_names.get(cam_id, f"ID_{cam_id}")
                    print(f"🛑 [{cam_label}] Tidak lagi di Node ini. Mematikan paksa...", flush=True)
                    old_thread, old_stop_event = active_threads.pop(cam_id)
                    old_stop_event.set()
                    proc = active_processes.pop(cam_id, None)
                    terminate_process_safely(proc, cam_label)
                    stopped_count += 1
            
            # B. Mulai thread untuk kamera baru (hanya jika thread lama benar-benar mati)
            for cam in cameras_list:
                cam_id = cam['id']
                existing = active_threads.get(cam_id)
                if existing is None or not existing[0].is_alive():
                    if existing is not None:
                        # Pastikan sinyal stop thread lama tetap aktif sebelum membuat yang baru
                        existing[1].set()
                    print(f"🌟 [CAM {cam_id}] Memulai thread auto-recording baru", flush=True)
                    stop_event = threading.Event()
                    t = threading.Thread(target=record_worker, args=(cam_id, cam['url'], stop_event), daemon=True)
                    t.start()
                    active_threads[cam_id] = (t, stop_event)
                    started_count += 1
        
        if started_count > 0 or stopped_count > 0:
            print(f"📊 Summary: {started_count} Started, {stopped_count} Stopped.", flush=True)

    # Jalankan recording pertama kali
    print(f"📡 DEBUG: Memulai thread perekaman...", flush=True)
    time.sleep(2) # Beri waktu Go2RTC startup
    manage_recording_threads(cameras)

    # 3. Setup Listener Real-time (dengan auto-retry jika DB Master belum siap saat jaringan baru pulih)
    print(f"📡 DEBUG: Menghubungkan ke Listener Database {DB_HOST}...", flush=True)
    conn = None
    while conn is None:
        conn = get_db_connection()
        if conn:
            conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
            curs = conn.cursor()
            print("👂 DEBUG: Menjalankan perintah LISTEN cctv_update...", flush=True)
            curs.execute("LISTEN cctv_update;")
            print("✅ LISTENER AKTIF. Menunggu sinyal real-time...", flush=True)
            # Jika startup awal gagal mengambil kamera karena jaringan mati, coba sync ulang setelah DB konek
            if not active_threads:
                recovered_cameras = sync_go2rtc_config_from_db()
                if recovered_cameras is not None:
                    manage_recording_threads(recovered_cameras)
        else:
            print("⚠️ DEBUG: Gagal konek ke DB untuk listener. Coba lagi dalam 5 detik...", flush=True)
            time.sleep(5)

    while True:
        try:
            if conn is None:
                conn = get_db_connection()
                if conn:
                    conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
                    curs = conn.cursor()
                    curs.execute("LISTEN cctv_update;")
                    print("🔄 Reconnected & Listening again.", flush=True)
                else:
                    time.sleep(5)
                    continue

            # Poll koneksi database
            conn.poll()
            while conn.notifies:
                notify = conn.notifies.pop(0)
                payload = notify.payload.strip()
                print(f"🔔 NOTIFIKASI MASUK: Payload='{payload}' (IP Node ini: '{NODE_IP}')", flush=True)
                
                if payload == NODE_IP or payload == 'ALL':
                    print("🔄 SINKRONISASI OTOMATIS DIMULAI...", flush=True)
                    updated_cameras = sync_go2rtc_config_from_db()
                    if updated_cameras is not None:
                        # ⏳ Jeda 2 detik agar Go2RTC siap sebelum direkam
                        time.sleep(2)
                        manage_recording_threads(updated_cameras)
                else:
                    print(f"⏭️ Notifikasi diabaikan. Payload '{payload}' tidak cocok.", flush=True)
            
            # Tidur sebentar agar tidak membebani CPU (1 detik)
            time.sleep(1)
                        
        except (psycopg2.DatabaseError, psycopg2.OperationalError) as e:
            print(f"⚠️ Koneksi terputus: {e}. Mencoba reconnect dalam 5 detik...", flush=True)
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            conn = None
            time.sleep(5)
        except Exception as e:
            print(f"❌ Error in listener loop: {e}", flush=True)
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            conn = None
            time.sleep(5)
