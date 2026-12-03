# Verify Email

Panel lokal untuk mengelola banyak alamat email sementara (mail.tm): cek inbox, ambil link verifikasi,
klik verify tanpa buka tab baru, baca isi pesan lengkap, dan kelompokkan email ke folder.

Jalan sepenuhnya di komputer sendiri. Tanpa server luar, tanpa akun, tanpa internet kecuali ke `api.mail.tm`.

## Kenapa perlu server lokal

API mail.tm hanya mengirim header CORS untuk origin `https://mail.tm`, jadi halaman web biasa (file:// atau
localhost) tidak bisa memanggilnya langsung dari browser. `verify_mail.py` adalah proxy kecil (Python stdlib
saja, tanpa dependency) yang menyajikan halaman sekaligus meneruskan request ke API.

## Kebutuhan

- Python 3.10 atau lebih baru (stdlib saja, tidak perlu `pip install`)
- Windows / Linux / macOS

## Menjalankan

Windows: double-click **`Verifikasi Email.bat`**.

Manual:

```bash
python verify_mail.py
```

Server membuka `http://127.0.0.1:8788` sendiri di browser. Kalau port itu terpakai, server pindah ke 8789,
8790, dst. Tutup jendela terminal untuk mematikan server.

## Menyiapkan akun

Buat `accounts.json` di folder yang sama (lihat `accounts.example.json` untuk formatnya):

```json
[
  {
    "email": "contoh1@domain-aktif.com",
    "password": "PasswordAcak123",
    "batch": "Batch 1",
    "domain": "domain-aktif.com",
    "status": "aktif"
  }
]
```

`status` bernilai `aktif` atau `dicabut`. Domain mail.tm berganti dari waktu ke waktu — cek domain yang
sedang hidup lewat `https://api.mail.tm/domains` sebelum membuat akun baru.

Akun bisa dibuat manual lewat API mail.tm:

```bash
curl -X POST https://api.mail.tm/accounts \
  -H "Content-Type: application/json" \
  -d '{"address":"nama@domain-aktif.com","password":"PasswordAcak123"}'
```

## Fitur

- **Daftar akun** dengan email & password tersembunyi (tombol mata per baris, plus tombol global). Animasi
  huruf per huruf: buka dari kiri, tutup dari kanan.
- **Cek inbox** per akun — panel meluncur turun, baris tidak bergeser, ada **Refresh inbox** dan **Tutup**.
- **Cek semua** untuk memindai semua akun aktif sekaligus (paralel, dengan cache 45 detik).
- **Lihat selengkapnya** pada tiap pesan untuk membaca isi penuh (daftar inbox hanya memuat ringkasan).
- **Verify** langsung dari panel: link verifikasi diklik lewat proxy lokal, hasil redirect dicatat.
- **Folder / pack**: kelompokkan email pilihan ke folder bernama, bernomor urut 1..n, dengan Ganti nama,
  Hapus, dan Keluar per baris.
- **Asisten daftar**: tempel URL pendaftaran, tombol membuka situs + menyalin email; password disalin
  terpisah; status "terdaftar" ditandai manual. Form pendaftaran tetap diisi dan disubmit oleh pengguna.

## File data (tidak ikut repo)

Dibuat otomatis saat dipakai, dan sengaja di-`.gitignore` karena berisi kredensial:

| File | Isi |
|---|---|
| `accounts.json` | daftar email + password |
| `tokens.json` | cache token API |
| `verified.json` | catatan hasil verifikasi |
| `signups.json` | URL pendaftaran per akun |
| `folders.json` | folder dan anggotanya |

Jangan pernah commit file-file itu ke repo publik.

## Catatan

- Rate limit mail.tm nyata: pembuatan akun cepat atau pemindaian banyak akun bisa kena `429`. Panel
  menampilkan pesan "tunggu ~1 menit" alih-alih menggantung.
- Link verifikasi umumnya kedaluwarsa dalam ~24 jam.
- Semua request keluar lewat proxy lokal dengan guard SSRF: URL yang mengarah ke alamat privat/loopback
  ditolak, jadi panel tidak bisa dipakai memanggil server di jaringan sendiri.
