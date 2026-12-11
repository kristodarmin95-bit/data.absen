# Sistem Absensi Siswa

## Menjalankan di Windows

1. Pastikan Python 3.10 atau lebih baru terpasang.
2. Klik dua kali `run.bat`, atau jalankan dari PowerShell:

   ```powershell
   .\run.bat
   ```

   Skrip akan membuat virtual environment jika belum ada dan memasang
   dependensi dari `requirements.txt`.
3. Buka <http://127.0.0.1:5001> di browser. Biarkan jendela server terbuka
   selama aplikasi digunakan. Tekan `Ctrl+C` untuk menghentikannya.

Data siswa, absensi, dan sampel wajah disimpan di `absensi_siswa.db` di folder
proyek. Kamera memerlukan izin browser dan berjalan melalui `localhost` atau
HTTPS.

## Fitur yang tersedia

- Menambah dan menghapus siswa; tiga sampai lima sampel wajah dapat diambil saat
  pendaftaran untuk pengenalan otomatis.
- Mencatat kehadiran dengan pengenal wajah LBPH atau melalui pilihan manual.
- Melihat dashboard dan rekap, mencari data, menyaring tanggal, dan mengunduh CSV.

Pada menu **Absensi Wajah**, buka kamera, tekan **Ambil Foto**, periksa pratinjau,
lalu tekan **Kenali Wajah & Catat Absensi**. Pengenalan LBPH bersifat eksperimental
dan dipengaruhi pencahayaan, posisi wajah, serta kualitas sampel. Uji kecocokan
dengan data siswa sebelum digunakan untuk keputusan kehadiran; absensi manual
tetap tersedia sebagai cadangan.

## Akurasi LBPH

- Setiap absensi wajah menampilkan **kemiripan (%)** dan jarak LBPH.
  `kemiripan = (1 - jarak / 75) x 100`, dibatasi 0-100%. Jarak 0 = 100%, jarak
  di atas 75 = ditolak.
- Menu **Absensi Wajah > Uji Akurasi Model** menjalankan evaluasi
  Leave-One-Out dari sampel yang sudah didaftarkan (minimal 2 siswa, masing-masing
  minimal 2 sampel). Endpoint: `GET /api/akurasi`.

## Hadir lewat wajah, tidak hadir lewat manual

- **Hadir** hanya dicatat lewat **Absensi Wajah**. Absensi manual tidak bisa
  membuat status Hadir.
- Siswa yang tidak masuk diisi **manual** tanpa absen wajah sebagai **Sakit, Izin,
  atau Alpha**: lewat kartu *Siswa Tidak Hadir (Manual)* di menu Absensi Wajah, atau
  lewat daftar *Siswa Belum Absen Hari Ini* di Dashboard.
- **Rekap Absensi** punya tiga tab: *Hadir (Absen Wajah)*, *Tidak Hadir (Manual)*,
  dan *Semua*. Unduh CSV mengikuti tab, tanggal, dan pencarian yang aktif.
- Status Sakit/Izin/Alpha bisa diubah lewat dropdown di rekap. Catatan Hadir hasil
  wajah dilindungi (tidak bisa ditimpa manual) tetapi bisa **dihapus** bila salah kenali.
- Jika siswa sudah ditandai Sakit/Izin/Alpha lalu ternyata hadir dan wajahnya dikenali,
  status otomatis menjadi Hadir.

## Mencegah salah kenali

- `BATAS_JARAK` (default 75): jarak LBPH di atas angka ini ditolak. Perkecil
  (mis. 60) agar lebih ketat.
- `SELISIH_MINIMUM` (default 5): jika siswa paling mirip dan siswa kedua selisih
  jaraknya kurang dari ini, hasil dianggap ragu-ragu dan ditolak.
- Pesan penolakan menampilkan nilai jarak agar ambang mudah disesuaikan.

## Akun: setiap guru dan siswa punya login sendiri

Buka http://127.0.0.1:5001. Di halaman login ada tombol **Buat akun**.

**Guru**
- Akun guru **pertama** bebas dibuat tanpa kode (belum ada guru sama sekali).
- Guru berikutnya wajib memasukkan **kode pendaftaran guru**. Kode tampil di terminal saat
  server dijalankan dan di menu **Akun** (bisa dibuat ulang). Bagikan hanya ke guru.

**Siswa**
1. Guru lebih dulu mendaftarkan siswa (NIS, nama, kelas, 3-5 foto wajah) di **Data Siswa**.
2. Siswa memilih **Buat akun > Siswa**, mengisi NIS, username, dan password. Nama terisi
   otomatis dari data sekolah. Satu NIS hanya bisa punya satu akun.
3. Siswa masuk dengan username miliknya, lalu absen wajah. **Wajah harus sesuai dengan akun
   yang login**; absen untuk teman ditolak.

| | Siswa | Guru |
|---|---|---|
| Halaman | Hanya Absen Wajah | Dashboard, Data Siswa, Absensi Manual, Rekap, Uji Akurasi, Akun |
| Absen wajah | Ya (untuk dirinya sendiri) | Tidak |
| Lihat rekap / data siswa | Tidak | Ya |

Menu **Akun** (guru): lihat kode pendaftaran, daftar semua akun, reset password siswa yang
lupa, hapus akun, dan ganti password sendiri. Menghapus data siswa ikut menghapus akunnya.

Keamanan: password disimpan terenkripsi; login dan kode guru dikunci 60 detik setelah
5 kali salah; sesi berlaku 8 jam. Kunci sesi ada di file `.secret_key` (otomatis, jangan
dibagikan) atau variabel `SECRET_KEY`. Kode guru awal bisa diatur dengan variabel `KODE_GURU`.

Database versi lama tetap bisa dipakai: akun `guru` lama dipertahankan, sedangkan akun
`siswa` bersama dihapus (siswa membuat akun masing-masing).

## Hosting (GitHub + layanan hosting)

GitHub hanya menyimpan kode; aplikasi dijalankan di layanan hosting Python (mis. Render).

- Jangan upload database/foto siswa: `.gitignore` sudah mengecualikan `*.db` dan `.secret_key`.
  Gunakan repository **Private**.
- Perintah start di hosting: `gunicorn app:app --workers 1 --threads 4 --timeout 120`
  (tetap 1 worker; penghitung percobaan login disimpan di memori).
- Variabel lingkungan di hosting:
  - `SECRET_KEY` : teks acak panjang (agar sesi login tidak hilang saat restart).
  - `DI_BELAKANG_PROXY=1` : aktifkan saat di belakang HTTPS proxy (cookie Secure, IP asli).
  - `DB_PATH` : lokasi database di **disk permanen**, mis. `/var/data/absensi.db`.
- Setelah online, **segera buat akun guru pertama** (tanpa kode) sebelum orang lain membukanya.
- Kamera browser hanya bekerja di HTTPS atau localhost; hosting biasanya sudah HTTPS.
