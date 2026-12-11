from flask import (
    Flask, render_template, request, jsonify, session, make_response, g
)
import base64
import binascii
import os
import re
import secrets
import sqlite3
import time
from functools import wraps
from datetime import timedelta
from werkzeug.security import check_password_hash, generate_password_hash
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager

import cv2
import numpy as np

BASE_DIR = Path(__file__).resolve().parent
# Lokasi database. Di hosting, arahkan ke disk permanen lewat variabel DB_PATH.
DB_PATH = Path(os.environ.get("DB_PATH") or BASE_DIR / "absensi_siswa.db")
try:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
BATAS_FOTO = 2_000_000
# Ambang jarak LBPH: makin kecil jarak, makin mirip. Di atas ambang = ditolak.
BATAS_JARAK = 75
# Selisih jarak minimum antara siswa paling mirip dan siswa kedua paling mirip.
# Kalau selisihnya lebih kecil, hasil dianggap ragu-ragu dan ditolak.
SELISIH_MINIMUM = 5
# "Hadir" hanya boleh dicatat lewat absensi wajah. Status berikut diisi manual.
STATUS_TIDAK_HADIR = ("Sakit", "Izin", "Alpha")
PESAN_STATUS = "Pilih status: Sakit, Izin, atau Alpha."
PESAN_HADIR_WAJAH = "Status Hadir hanya bisa dicatat lewat absensi wajah."

app = Flask(
    __name__,
    template_folder=str(BASE_DIR),
    static_folder=str(BASE_DIR / "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 12_000_000


# =========================
# KUNCI SESI & PENGATURAN LOGIN
# =========================
def muat_kunci_rahasia():
    dari_env = os.environ.get("SECRET_KEY")
    if dari_env:
        return dari_env

    berkas = BASE_DIR / ".secret_key"
    try:
        if berkas.exists():
            return berkas.read_text().strip()
        kunci = secrets.token_hex(32)
        berkas.write_text(kunci)
        return kunci
    except OSError:
        return secrets.token_hex(32)


app.config.update(
    SECRET_KEY=muat_kunci_rahasia(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)

# Di hosting (di belakang proxy HTTPS): alamat IP asli dan cookie aman.
if os.environ.get("DI_BELAKANG_PROXY") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    app.config["SESSION_COOKIE_SECURE"] = True

# Batas percobaan salah (login / kode guru) sebelum dikunci sementara.
PERCOBAAN_MAKSIMUM = 5
KUNCI_DETIK = 60
POLA_USERNAME = re.compile(r"^[a-z0-9._-]{3,30}$")
gagal_login = {}


# =========================
# KONEKSI DATABASE
# =========================
@contextmanager
def koneksi_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def buat_kode_acak():
    return "GURU-" + secrets.token_hex(4).upper()


def ambil_kode_guru(conn):
    baris = conn.execute(
        "SELECT nilai FROM pengaturan WHERE kunci = 'kode_guru'"
    ).fetchone()
    return baris["nilai"]


# =========================
# MEMBUAT TABEL
# =========================
def inisialisasi_db():
    with koneksi_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS siswa (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nis TEXT NOT NULL UNIQUE,
                nama TEXT NOT NULL,
                kelas TEXT NOT NULL,
                foto TEXT,
                dibuat_pada TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS absensi (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                siswa_id INTEGER NOT NULL,
                tanggal TEXT NOT NULL,
                waktu TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Hadir',
                dibuat_pada TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (siswa_id)
                    REFERENCES siswa(id) ON DELETE CASCADE,
                UNIQUE (siswa_id, tanggal)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS foto_siswa (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                siswa_id INTEGER NOT NULL,
                foto TEXT NOT NULL,
                dibuat_pada TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (siswa_id)
                    REFERENCES siswa(id) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS pengguna (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                peran TEXT NOT NULL CHECK (peran IN ('guru', 'siswa')),
                nama TEXT NOT NULL DEFAULT '',
                siswa_id INTEGER REFERENCES siswa(id) ON DELETE CASCADE
            )
        """)

        # Migrasi dari versi lama (akun bersama "guru" dan "siswa").
        kolom = {
            baris["name"]
            for baris in conn.execute("PRAGMA table_info(pengguna)")
        }
        if "nama" not in kolom:
            conn.execute(
                "ALTER TABLE pengguna ADD COLUMN nama TEXT NOT NULL DEFAULT ''"
            )
        if "siswa_id" not in kolom:
            conn.execute(
                "ALTER TABLE pengguna ADD COLUMN siswa_id INTEGER "
                "REFERENCES siswa(id) ON DELETE CASCADE"
            )
        conn.execute("UPDATE pengguna SET nama = username WHERE nama = ''")
        # Akun siswa bersama versi lama tidak terhubung ke data siswa -> dihapus.
        conn.execute(
            "DELETE FROM pengguna WHERE peran = 'siswa' AND siswa_id IS NULL"
        )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS pengaturan (
                kunci TEXT PRIMARY KEY,
                nilai TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT OR IGNORE INTO pengaturan (kunci, nilai) VALUES ('kode_guru', ?)",
            (os.environ.get("KODE_GURU") or buat_kode_acak(),),
        )


def ekstrak_wajah(foto_data):
    if not isinstance(foto_data, str) or not foto_data.startswith("data:image/"):
        raise ValueError("Format foto tidak valid.")

    try:
        header, payload = foto_data.split(",", 1)
        if ";base64" not in header or len(foto_data) > BATAS_FOTO:
            raise ValueError("Ukuran atau format foto tidak valid.")
        isi_foto = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("Data foto tidak valid atau terlalu besar.") from error

    gambar = cv2.imdecode(
        np.frombuffer(isi_foto, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )
    if gambar is None:
        raise ValueError("Foto tidak dapat dibaca.")

    cascade = cv2.CascadeClassifier(
        str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
    )
    if cascade.empty():
        raise RuntimeError("Model deteksi wajah OpenCV tidak ditemukan.")

    wajah = cascade.detectMultiScale(
        gambar,
        scaleFactor=1.1,
        minNeighbors=5,
        minSize=(80, 80),
    )
    if len(wajah) == 0:
        raise ValueError("Wajah tidak ditemukan. Pastikan wajah terlihat jelas.")

    x, y, lebar, tinggi = max(wajah, key=lambda kotak: kotak[2] * kotak[3])
    potongan = gambar[y:y + tinggi, x:x + lebar]
    potongan = cv2.resize(potongan, (200, 200))
    return cv2.equalizeHist(potongan)


def hitung_kemiripan(jarak):
    """Ubah jarak LBPH menjadi skor kemiripan 0-100%.

    Jarak 0 (identik) -> 100%. Jarak sama dengan ambang -> 0%.
    Ini skor relatif terhadap ambang, bukan probabilitas statistik.
    """
    persen = (1 - float(jarak) / BATAS_JARAK) * 100
    return round(max(0.0, min(100.0, persen)), 2)


def peringkat_siswa(pengenal, wajah):
    """Daftar (id_siswa, jarak_terbaik) diurutkan dari yang paling mirip."""
    kolektor = cv2.face.StandardCollector_create()
    pengenal.predict_collect(wajah, kolektor)
    terbaik = {}
    for label, jarak in kolektor.getResults(True):
        label = int(label)
        if label not in terbaik or jarak < terbaik[label]:
            terbaik[label] = float(jarak)
    return sorted(terbaik.items(), key=lambda item: item[1])


def tanggal_valid(teks):
    try:
        tanggal = datetime.strptime(teks, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if tanggal > datetime.now().date():
        return None
    return tanggal.strftime("%Y-%m-%d")


def kumpulkan_sampel(conn):
    """Ambil semua sampel wajah (sudah diproses) beserta label siswa."""
    siswa = conn.execute("SELECT id, foto FROM siswa ORDER BY id").fetchall()
    sampel_db = conn.execute(
        "SELECT siswa_id, foto FROM foto_siswa ORDER BY id"
    ).fetchall()

    foto_per_siswa = {}
    for sampel in sampel_db:
        foto_per_siswa.setdefault(sampel["siswa_id"], []).append(sampel["foto"])

    wajah_latih = []
    label_latih = []
    for data_siswa in siswa:
        foto_siswa = foto_per_siswa.get(data_siswa["id"])
        if not foto_siswa and data_siswa["foto"]:
            foto_siswa = [data_siswa["foto"]]

        for foto in foto_siswa or []:
            try:
                wajah_latih.append(ekstrak_wajah(foto))
                label_latih.append(data_siswa["id"])
            except ValueError:
                continue
    return wajah_latih, label_latih


# Buat tabel juga saat aplikasi dijalankan melalui `flask --app app run`.
inisialisasi_db()


# =========================
# LOGIN, PENDAFTARAN AKUN, DAN PEMBATASAN AKSES
# =========================
def sisa_kunci(kunci):
    catatan = gagal_login.get(kunci)
    if catatan and catatan["sampai"] > time.time():
        return int(catatan["sampai"] - time.time()) + 1
    return 0


def catat_gagal(kunci):
    catatan = gagal_login.setdefault(kunci, {"jumlah": 0, "sampai": 0})
    catatan["jumlah"] += 1
    if catatan["jumlah"] >= PERCOBAAN_MAKSIMUM:
        catatan["jumlah"] = 0
        catatan["sampai"] = time.time() + KUNCI_DETIK


def pengguna_saat_ini():
    """Akun yang sedang masuk (dicek ulang ke database tiap permintaan)."""
    id_pengguna = session.get("pengguna_id")
    if id_pengguna is None:
        return None
    with koneksi_db() as conn:
        return conn.execute(
            "SELECT id, username, nama, peran, siswa_id FROM pengguna WHERE id = ?",
            (id_pengguna,),
        ).fetchone()


def wajib_peran(*peran_diizinkan):
    """Hanya izinkan akun dengan peran tertentu (guru / siswa)."""
    def pembungkus(fungsi):
        @wraps(fungsi)
        def dalam(*args, **kwargs):
            pengguna = pengguna_saat_ini()
            if pengguna is None:
                session.clear()
                return jsonify({"error": "Silakan masuk terlebih dahulu."}), 401
            if pengguna["peran"] not in peran_diizinkan:
                return jsonify({
                    "error": "Akun ini tidak memiliki akses ke fitur tersebut."
                }), 403
            g.pengguna = pengguna
            return fungsi(*args, **kwargs)
        return dalam
    return pembungkus


@app.route("/api/status-pendaftaran", methods=["GET"])
def status_pendaftaran():
    with koneksi_db() as conn:
        ada = conn.execute(
            "SELECT 1 FROM pengguna WHERE peran = 'guru' LIMIT 1"
        ).fetchone()
    return jsonify({"guru_ada": ada is not None})


@app.route("/api/daftar", methods=["POST"])
def daftar_akun():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data pendaftaran tidak valid."}), 400

    peran = str(data.get("peran", "")).strip().lower()
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))[:200]

    if peran not in ("guru", "siswa"):
        return jsonify({"error": "Pilih jenis akun: guru atau siswa."}), 400
    if not POLA_USERNAME.match(username):
        return jsonify({
            "error": "Username 3-30 karakter: huruf kecil, angka, titik, "
                     "garis bawah, atau strip (tanpa spasi)."
        }), 400
    if len(password) < 6:
        return jsonify({"error": "Password minimal 6 karakter."}), 400

    with koneksi_db() as conn:
        if conn.execute(
            "SELECT 1 FROM pengguna WHERE username = ?", (username,)
        ).fetchone():
            return jsonify({"error": "Username sudah dipakai. Pilih yang lain."}), 409

        siswa_id = None
        if peran == "guru":
            nama = " ".join(str(data.get("nama", "")).split())[:100]
            if len(nama) < 2:
                return jsonify({"error": "Nama lengkap wajib diisi."}), 400

            sudah_ada_guru = conn.execute(
                "SELECT 1 FROM pengguna WHERE peran = 'guru' LIMIT 1"
            ).fetchone()
            # Akun guru pertama bebas dibuat; berikutnya wajib memakai kode.
            if sudah_ada_guru:
                kunci = ("kode", request.remote_addr)
                sisa = sisa_kunci(kunci)
                if sisa:
                    return jsonify({
                        "error": f"Terlalu banyak percobaan. Coba lagi dalam {sisa} detik."
                    }), 429
                kode = str(data.get("kode", "")).strip()
                if not secrets.compare_digest(
                    kode.encode(), ambil_kode_guru(conn).encode()
                ):
                    catat_gagal(kunci)
                    return jsonify({
                        "error": "Kode pendaftaran guru salah. Minta kodenya ke guru "
                                 "yang sudah punya akun."
                    }), 403
                gagal_login.pop(kunci, None)
        else:
            nis = str(data.get("nis", "")).strip()
            if not nis:
                return jsonify({"error": "NIS wajib diisi."}), 400
            siswa = conn.execute(
                "SELECT id, nama FROM siswa WHERE nis = ?", (nis,)
            ).fetchone()
            if siswa is None:
                return jsonify({
                    "error": "NIS tidak ditemukan. Minta guru mendaftarkan data "
                             "dan wajah Anda terlebih dahulu."
                }), 404
            if conn.execute(
                "SELECT 1 FROM pengguna WHERE siswa_id = ?", (siswa["id"],)
            ).fetchone():
                return jsonify({
                    "error": "NIS ini sudah memiliki akun. Hubungi guru jika lupa password."
                }), 409
            nama, siswa_id = siswa["nama"], siswa["id"]

        conn.execute(
            "INSERT INTO pengguna (username, password_hash, peran, nama, siswa_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, generate_password_hash(password), peran, nama, siswa_id),
        )

    return jsonify({
        "message": "Akun berhasil dibuat. Silakan masuk.",
        "username": username,
        "nama": nama,
        "peran": peran,
    }), 201


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data login tidak valid."}), 400

    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))[:200]
    peran = str(data.get("peran", "")).strip().lower()

    kunci = ("login", request.remote_addr, username)
    sisa = sisa_kunci(kunci)
    if sisa:
        return jsonify({
            "error": f"Terlalu banyak percobaan gagal. Coba lagi dalam {sisa} detik."
        }), 429

    with koneksi_db() as conn:
        pengguna = conn.execute(
            "SELECT id, username, nama, password_hash, peran "
            "FROM pengguna WHERE username = ?",
            (username,),
        ).fetchone()

    valid = pengguna is not None and check_password_hash(
        pengguna["password_hash"], password
    )
    if not valid:
        catat_gagal(kunci)
        return jsonify({"error": "Username atau password salah."}), 401

    if peran and pengguna["peran"] != peran:
        return jsonify({
            "error": f"Akun ini bukan akun {peran}. Pilih jenis akun yang sesuai."
        }), 403

    gagal_login.pop(kunci, None)
    session.clear()
    session["pengguna_id"] = pengguna["id"]
    session.permanent = True

    return jsonify({
        "message": "Berhasil masuk.",
        "username": pengguna["username"],
        "nama": pengguna["nama"],
        "peran": pengguna["peran"],
    })


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"message": "Berhasil keluar."})


@app.route("/api/saya", methods=["GET"])
@wajib_peran("guru", "siswa")
def info_pengguna():
    return jsonify({
        "username": g.pengguna["username"],
        "nama": g.pengguna["nama"],
        "peran": g.pengguna["peran"],
    })


@app.route("/api/akun/password", methods=["POST"])
@wajib_peran("guru", "siswa")
def ganti_password_sendiri():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data tidak valid."}), 400

    lama = str(data.get("password_lama", ""))[:200]
    baru = str(data.get("password_baru", ""))[:200]
    if len(baru) < 6:
        return jsonify({"error": "Password baru minimal 6 karakter."}), 400

    with koneksi_db() as conn:
        baris = conn.execute(
            "SELECT password_hash FROM pengguna WHERE id = ?",
            (g.pengguna["id"],),
        ).fetchone()
        if not check_password_hash(baris["password_hash"], lama):
            return jsonify({"error": "Password saat ini salah."}), 403
        conn.execute(
            "UPDATE pengguna SET password_hash = ? WHERE id = ?",
            (generate_password_hash(baru), g.pengguna["id"]),
        )

    return jsonify({"message": "Password berhasil diganti."})


# ----- Pengelolaan akun oleh guru -----
@app.route("/api/pengguna", methods=["GET"])
@wajib_peran("guru")
def daftar_pengguna():
    with koneksi_db() as conn:
        baris = conn.execute("""
            SELECT p.id, p.username, p.nama, p.peran, s.nis
            FROM pengguna p
            LEFT JOIN siswa s ON s.id = p.siswa_id
            ORDER BY p.peran, p.nama
        """).fetchall()

    return jsonify([
        {**dict(b), "saya": b["id"] == g.pengguna["id"]} for b in baris
    ])


@app.route("/api/pengguna/<int:pengguna_id>/password", methods=["POST"])
@wajib_peran("guru")
def reset_password_siswa(pengguna_id):
    data = request.get_json(silent=True)
    baru = str((data or {}).get("password_baru", ""))[:200]
    if len(baru) < 6:
        return jsonify({"error": "Password baru minimal 6 karakter."}), 400

    with koneksi_db() as conn:
        akun = conn.execute(
            "SELECT peran FROM pengguna WHERE id = ?", (pengguna_id,)
        ).fetchone()
        if akun is None:
            return jsonify({"error": "Akun tidak ditemukan."}), 404
        if akun["peran"] != "siswa":
            return jsonify({
                "error": "Guru hanya bisa mereset password akun siswa. "
                         "Akun guru mengganti passwordnya sendiri."
            }), 403
        conn.execute(
            "UPDATE pengguna SET password_hash = ? WHERE id = ?",
            (generate_password_hash(baru), pengguna_id),
        )

    return jsonify({"message": "Password akun siswa berhasil direset."})


@app.route("/api/pengguna/<int:pengguna_id>", methods=["DELETE"])
@wajib_peran("guru")
def hapus_pengguna(pengguna_id):
    if pengguna_id == g.pengguna["id"]:
        return jsonify({"error": "Akun yang sedang dipakai tidak bisa dihapus."}), 400

    with koneksi_db() as conn:
        hasil = conn.execute("DELETE FROM pengguna WHERE id = ?", (pengguna_id,))
        if hasil.rowcount == 0:
            return jsonify({"error": "Akun tidak ditemukan."}), 404

    return jsonify({"message": "Akun berhasil dihapus."})


@app.route("/api/kode-guru", methods=["GET"])
@wajib_peran("guru")
def lihat_kode_guru():
    with koneksi_db() as conn:
        return jsonify({"kode": ambil_kode_guru(conn)})


@app.route("/api/kode-guru", methods=["POST"])
@wajib_peran("guru")
def ubah_kode_guru():
    data = request.get_json(silent=True) or {}
    kode = str(data.get("kode", "")).strip() or buat_kode_acak()
    if not 6 <= len(kode) <= 40:
        return jsonify({"error": "Kode harus 6-40 karakter."}), 400

    with koneksi_db() as conn:
        conn.execute(
            "UPDATE pengaturan SET nilai = ? WHERE kunci = 'kode_guru'", (kode,)
        )
    return jsonify({"kode": kode, "message": "Kode pendaftaran guru diperbarui."})


# =========================
# HALAMAN UTAMA (SESUAI PERAN)
# =========================
@app.route("/")
def beranda():
    pengguna = pengguna_saat_ini()
    halaman = {
        "guru": "index.html",
        "siswa": "siswa.html",
    }.get(pengguna["peran"] if pengguna else None, "login.html")

    respons = make_response(render_template(halaman))
    respons.headers["Cache-Control"] = "no-store"
    return respons


# =========================
# MENAMPILKAN DATA SISWA
# =========================
@app.route("/api/siswa", methods=["GET"])
@wajib_peran("guru")
def daftar_siswa():
    with koneksi_db() as conn:
        data = conn.execute("""
            SELECT id, nis, nama, kelas, foto
            FROM siswa
            ORDER BY id DESC
        """).fetchall()

    return jsonify([dict(row) for row in data])


# =========================
# MENAMBAH DATA SISWA
# =========================
@app.route("/api/siswa", methods=["POST"])
@wajib_peran("guru")
def tambah_siswa():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data siswa tidak valid."}), 400

    nis = str(data.get("nis", "")).strip()
    nama = str(data.get("nama", "")).strip()
    kelas = str(data.get("kelas", "")).strip()
    foto = data.get("foto", "")
    foto_sampel = data.get("fotoSampel")

    if not nis or not nama or not kelas:
        return jsonify({
            "error": "NIS, nama, dan kelas wajib diisi."
        }), 400

    if foto_sampel is None:
        foto_sampel = []
    elif not isinstance(foto_sampel, list) or len(foto_sampel) > 5:
        return jsonify({"error": "Maksimal lima foto wajah dapat disimpan."}), 400

    if foto is None:
        foto = ""
    elif not isinstance(foto, str):
        return jsonify({"error": "Format foto tidak valid."}), 400

    if foto and not foto.startswith("data:image/"):
        return jsonify({"error": "Format foto tidak valid."}), 400

    if foto_sampel and len(foto_sampel) < 3:
        return jsonify({
            "error": "Ambil minimal tiga foto wajah, atau hapus sampel untuk mendaftar tanpa foto."
        }), 400

    if not foto_sampel and foto:
        foto_sampel = [foto]

    for sampel in foto_sampel:
        try:
            ekstrak_wajah(sampel)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400

    try:
        with koneksi_db() as conn:
            hasil = conn.execute("""
                INSERT INTO siswa (nis, nama, kelas, foto)
                VALUES (?, ?, ?, ?)
            """, (
                nis,
                nama,
                kelas,
                foto or (foto_sampel[0] if foto_sampel else ""),
            ))
            siswa_id = hasil.lastrowid
            conn.executemany(
                "INSERT INTO foto_siswa (siswa_id, foto) VALUES (?, ?)",
                [(siswa_id, sampel) for sampel in foto_sampel],
            )

        return jsonify({
            "message": "Data siswa berhasil disimpan."
        }), 201

    except sqlite3.IntegrityError:
        return jsonify({
            "error": "NIS sudah terdaftar."
        }), 409


# =========================
# MENGHAPUS DATA SISWA
# =========================
@app.route("/api/siswa/<int:siswa_id>", methods=["DELETE"])
@wajib_peran("guru")
def hapus_siswa(siswa_id):
    with koneksi_db() as conn:
        hasil = conn.execute(
            "DELETE FROM siswa WHERE id = ?",
            (siswa_id,)
        )

        if hasil.rowcount == 0:
            return jsonify({
                "error": "Data siswa tidak ditemukan."
            }), 404

    return jsonify({
        "message": "Data siswa berhasil dihapus."
    })


# =========================
# MENAMPILKAN REKAP ABSENSI
# =========================
@app.route("/api/absensi", methods=["GET"])
@wajib_peran("guru")
def daftar_absensi():
    with koneksi_db() as conn:
        data = conn.execute("""
            SELECT
                a.id,
                a.siswa_id,
                s.nis,
                s.nama,
                s.kelas,
                a.tanggal,
                a.waktu,
                a.status
            FROM absensi a
            JOIN siswa s ON a.siswa_id = s.id
            ORDER BY a.tanggal DESC, a.waktu DESC
        """).fetchall()

    return jsonify([dict(row) for row in data])


# =========================
# MENYIMPAN ABSENSI (MANUAL: Hadir/Sakit/Izin/Alpha)
# =========================
@app.route("/api/absensi", methods=["POST"])
@wajib_peran("guru")
def catat_absensi():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data absensi tidak valid."}), 400

    nis = str(data.get("nis", "")).strip()
    status = str(data.get("status", "")).strip().capitalize()

    if not nis:
        return jsonify({
            "error": "NIS wajib diisi."
        }), 400

    if status == "Hadir":
        return jsonify({"error": PESAN_HADIR_WAJAH}), 400

    if status not in STATUS_TIDAK_HADIR:
        return jsonify({"error": PESAN_STATUS}), 400

    sekarang = datetime.now()
    tanggal = sekarang.strftime("%Y-%m-%d")
    if data.get("tanggal"):
        tanggal = tanggal_valid(data.get("tanggal"))
        if tanggal is None:
            return jsonify({
                "error": "Tanggal tidak valid (format YYYY-MM-DD, tidak boleh masa depan)."
            }), 400
    waktu = sekarang.strftime("%H:%M:%S")

    with koneksi_db() as conn:
        siswa = conn.execute(
            "SELECT id FROM siswa WHERE nis = ?",
            (nis,)
        ).fetchone()

        if siswa is None:
            return jsonify({
                "error": "NIS tidak ditemukan."
            }), 404

        ada = conn.execute(
            "SELECT id, status FROM absensi WHERE siswa_id = ? AND tanggal = ?",
            (siswa["id"], tanggal),
        ).fetchone()

        if ada is not None:
            if ada["status"] == "Hadir":
                return jsonify({
                    "error": (
                        "Siswa sudah tercatat Hadir lewat absensi wajah. "
                        "Jika itu salah, hapus dulu catatannya di Rekap Absensi."
                    )
                }), 409
            if ada["status"] == status:
                return jsonify({
                    "error": f"Siswa sudah tercatat {status} pada tanggal ini."
                }), 409
            conn.execute(
                "UPDATE absensi SET status = ?, waktu = ? WHERE id = ?",
                (status, waktu, ada["id"]),
            )
            pesan = f"Status diubah dari {ada['status']} menjadi {status}."
            kode = 200
        else:
            conn.execute("""
                INSERT INTO absensi
                    (siswa_id, tanggal, waktu, status)
                VALUES (?, ?, ?, ?)
            """, (siswa["id"], tanggal, waktu, status))
            pesan = "Absensi berhasil disimpan."
            kode = 201

    return jsonify({
        "message": pesan,
        "nis": nis,
        "tanggal": tanggal,
        "waktu": waktu,
        "status": status
    }), kode


# =========================
# KOREKSI & HAPUS ABSENSI
# =========================
@app.route("/api/absensi/<int:absensi_id>", methods=["PUT"])
@wajib_peran("guru")
def ubah_absensi(absensi_id):
    data = request.get_json(silent=True)
    status = str((data or {}).get("status", "")).strip().capitalize()
    if status == "Hadir":
        return jsonify({"error": PESAN_HADIR_WAJAH}), 400
    if status not in STATUS_TIDAK_HADIR:
        return jsonify({"error": PESAN_STATUS}), 400

    with koneksi_db() as conn:
        ada = conn.execute(
            "SELECT status FROM absensi WHERE id = ?", (absensi_id,)
        ).fetchone()
        if ada is None:
            return jsonify({"error": "Data absensi tidak ditemukan."}), 404
        if ada["status"] == "Hadir":
            return jsonify({
                "error": (
                    "Catatan Hadir hasil absen wajah tidak bisa diubah. "
                    "Hapus catatannya bila salah."
                )
            }), 409
        conn.execute(
            "UPDATE absensi SET status = ? WHERE id = ?",
            (status, absensi_id),
        )

    return jsonify({"message": f"Status diubah menjadi {status}."})


@app.route("/api/absensi/<int:absensi_id>", methods=["DELETE"])
@wajib_peran("guru")
def hapus_absensi(absensi_id):
    with koneksi_db() as conn:
        hasil = conn.execute(
            "DELETE FROM absensi WHERE id = ?",
            (absensi_id,),
        )
        if hasil.rowcount == 0:
            return jsonify({"error": "Data absensi tidak ditemukan."}), 404

    return jsonify({"message": "Data absensi berhasil dihapus."})


# =========================
# ABSENSI WAJAH (LBPH)
# =========================
@app.route("/api/absensi/wajah", methods=["POST"])
@wajib_peran("siswa")
def catat_absensi_wajah():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Data foto absensi tidak valid."}), 400

    try:
        wajah_input = ekstrak_wajah(data.get("foto"))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400

    with koneksi_db() as conn:
        wajah_latih, label_latih = kumpulkan_sampel(conn)

    if not wajah_latih:
        return jsonify({
            "error": "Belum ada foto wajah siswa yang dapat digunakan untuk pengenalan."
        }), 400

    pengenal = cv2.face.LBPHFaceRecognizer_create()
    pengenal.train(wajah_latih, np.asarray(label_latih, dtype=np.int32))
    peringkat = peringkat_siswa(pengenal, wajah_input)
    label, jarak = peringkat[0]

    if jarak > BATAS_JARAK:
        return jsonify({
            "error": (
                f"Wajah tidak cocok dengan data siswa (jarak terdekat "
                f"{jarak:.1f}, ambang {BATAS_JARAK}). "
                "Coba lagi dengan pencahayaan yang baik."
            )
        }), 404

    selisih = None
    if len(peringkat) > 1:
        selisih = peringkat[1][1] - jarak
        if selisih < SELISIH_MINIMUM:
            return jsonify({
                "error": (
                    f"Hasil pengenalan ragu-ragu (jarak terdekat "
                    f"{peringkat[0][1]:.1f} dan {peringkat[1][1]:.1f} hampir sama). "
                    "Ambil foto ulang dengan cahaya lebih baik dan wajah menghadap lurus, "
                    "atau minta bantuan guru."
                )
            }), 422

    if g.pengguna["siswa_id"] is None or int(label) != g.pengguna["siswa_id"]:
        return jsonify({
            "error": (
                "Wajah yang dikenali tidak sesuai dengan akun yang sedang masuk. "
                "Absen hanya bisa dilakukan untuk diri sendiri."
            )
        }), 403

    sekarang = datetime.now()
    tanggal = sekarang.strftime("%Y-%m-%d")
    waktu = sekarang.strftime("%H:%M:%S")

    with koneksi_db() as conn:
        data_siswa = conn.execute(
            "SELECT id, nis, nama, kelas FROM siswa WHERE id = ?",
            (int(label),),
        ).fetchone()
        if data_siswa is None:
            return jsonify({
                "error": "Data siswa hasil pengenalan tidak ditemukan."
            }), 404

        ada = conn.execute(
            "SELECT id, status FROM absensi WHERE siswa_id = ? AND tanggal = ?",
            (data_siswa["id"], tanggal),
        ).fetchone()

        if ada is not None and ada["status"] == "Hadir":
            return jsonify({
                "error": f"{data_siswa['nama']} sudah absen hari ini."
            }), 409

        if ada is not None:
            # Sebelumnya tercatat Sakit/Izin/Alpha, tetapi ternyata hadir.
            conn.execute(
                "UPDATE absensi SET status = 'Hadir', waktu = ? WHERE id = ?",
                (waktu, ada["id"]),
            )
        else:
            conn.execute("""
                INSERT INTO absensi (siswa_id, tanggal, waktu, status)
                VALUES (?, ?, ?, 'Hadir')
            """, (data_siswa["id"], tanggal, waktu))

    return jsonify({
        "message": f"Absensi berhasil: {data_siswa['nama']}.",
        "nis": data_siswa["nis"],
        "nama": data_siswa["nama"],
        "kelas": data_siswa["kelas"],
        "tanggal": tanggal,
        "waktu": waktu,
        "status": "Hadir",
        "jarak": round(float(jarak), 2),
        "kemiripan": hitung_kemiripan(jarak),
        "batas_jarak": BATAS_JARAK,
        "selisih": None if selisih is None else round(selisih, 2),
    }), 201


# =========================
# EVALUASI AKURASI MODEL (LEAVE-ONE-OUT)
# =========================
@app.route("/api/akurasi", methods=["GET"])
@wajib_peran("guru")
def evaluasi_akurasi():
    """Uji akurasi LBPH dengan Leave-One-Out pada sampel yang tersimpan.

    Setiap sampel diambil sebagai data uji, model dilatih dari sampel lain,
    lalu hasil prediksi dibandingkan dengan pemilik sampel sebenarnya.
    """
    with koneksi_db() as conn:
        nama = {
            baris["id"]: baris["nama"]
            for baris in conn.execute("SELECT id, nama FROM siswa")
        }
        wajah, label = kumpulkan_sampel(conn)

    jumlah_per_siswa = {}
    for id_siswa in label:
        jumlah_per_siswa[id_siswa] = jumlah_per_siswa.get(id_siswa, 0) + 1

    # Hanya siswa dengan minimal 2 sampel yang bisa diuji (1 uji, sisanya latih).
    layak = {i for i, n in jumlah_per_siswa.items() if n >= 2}
    if len(layak) < 2:
        return jsonify({
            "error": "Uji akurasi butuh minimal 2 siswa dengan masing-masing "
                     "minimal 2 sampel wajah."
        }), 400

    benar = 0
    benar_dengan_ambang = 0
    total = 0
    total_jarak = 0.0
    per_siswa = {i: {"benar": 0, "total": 0} for i in layak}

    for indeks, label_asli in enumerate(label):
        if label_asli not in layak:
            continue

        data_latih = [w for j, w in enumerate(wajah) if j != indeks]
        label_data_latih = [l for j, l in enumerate(label) if j != indeks]

        pengenal = cv2.face.LBPHFaceRecognizer_create()
        pengenal.train(data_latih, np.asarray(label_data_latih, dtype=np.int32))
        peringkat = peringkat_siswa(pengenal, wajah[indeks])
        label_tebakan, jarak = peringkat[0]
        diterima = jarak <= BATAS_JARAK and (
            len(peringkat) == 1
            or peringkat[1][1] - jarak >= SELISIH_MINIMUM
        )

        total += 1
        total_jarak += float(jarak)
        per_siswa[label_asli]["total"] += 1
        if int(label_tebakan) == label_asli:
            benar += 1
            per_siswa[label_asli]["benar"] += 1
            if diterima:
                benar_dengan_ambang += 1

    return jsonify({
        "metode": "LBPH - Leave-One-Out",
        "jumlah_uji": total,
        "jumlah_benar": benar,
        "akurasi": round(benar / total * 100, 2),
        "akurasi_dengan_ambang": round(benar_dengan_ambang / total * 100, 2),
        "batas_jarak": BATAS_JARAK,
        "selisih_minimum": SELISIH_MINIMUM,
        "rata_rata_jarak": round(total_jarak / total, 2),
        "per_siswa": [
            {
                "nama": nama.get(i, str(i)),
                "benar": d["benar"],
                "total": d["total"],
                "akurasi": round(d["benar"] / d["total"] * 100, 2),
            }
            for i, d in per_siswa.items()
        ],
    })


# =========================
# MENJALANKAN APLIKASI
# =========================
if __name__ == "__main__":
    with koneksi_db() as conn:
        ada_guru = conn.execute(
            "SELECT 1 FROM pengguna WHERE peran = 'guru' LIMIT 1"
        ).fetchone()
        print(f"Kode pendaftaran guru: {ambil_kode_guru(conn)} "
              "(juga tampil di menu Akun halaman guru)")
    if not ada_guru:
        print("Belum ada akun guru: akun guru pertama bisa dibuat "
              "tanpa kode lewat tombol Buat Akun.")
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
    )