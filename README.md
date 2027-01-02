# ai-pricing-tracker

Arsip harian harga tool AI, developer, dan SaaS produktivitas.

Yang jadi aset bukan harga hari ini — siapa pun bisa membuka halaman harga
Cursor. Yang tidak dimiliki siapa pun adalah **riwayatnya**: kapan berubah,
dari berapa ke berapa, fitur apa yang diam-diam pindah tier. Data itu hanya
ada kalau dikumpulkan sejak hari pertama.

Riwayat git repo ini **adalah** arsipnya. Setiap commit harian adalah snapshot
bertanggal yang bisa diverifikasi siapa pun.

**Halaman publik:** https://szeto214.github.io/ai-pricing-tracker/ — dibangun
ulang otomatis setiap hari dari `data/`, gratis untuk dibaca, setiap angka
menautkan balik ke halaman harga resminya.

---

## Status

Fase 1 (bulan 1–3): mengumpulkan setiap hari; halaman publik statis sudah
terbit sejak 10/09/2026.

- [x] Pengumpul data + normalisasi + hash stabil
- [x] Ekstraktor hybrid (adapter → JSON-LD → heuristik DOM) + harga per-baris tabel
- [x] Pembanding + log perubahan append-only + catatan koreksi
- [x] GitHub Actions harian (jadwal utama + cadangan)
- [x] Validasi target terhadap situs sungguhan (`validate-targets`)
- [x] Situs statis (`scripts/build_site.py` → `docs/`)
- [ ] Membaca lebih banyak halaman API dengan benar (lebih penting daripada menambah target)

---

## Cara pakai

```bash
pip install -r requirements.txt

python -m tests.test_pipeline            # uji pipeline, tidak menyentuh internet
python -m scripts.check_targets          # cek daftar target ke situs sungguhan
python -m collector.run --limit 5 --dry-run
python -m collector.run                  # jalan penuh (sekali per hari)
python -m collector.run --only cursor,vercel --force
python scripts/summarize_run.py --markdown
```

Penjaga sekali-per-hari aktif secara otomatis: target yang sudah berhasil
diambil hari ini akan dilewati kecuali kamu memakai `--force`.

---

## Tata letak data

```
data/current/<slug>.json    keadaan terkini: hash, paket, tabel harga
data/current/<slug>.txt     teks halaman ternormalisasi  <- `git diff` di sini
                            langsung menunjukkan apa yang berubah
data/raw/<slug>/<tgl>.html.gz   HTML bersih, HANYA ditulis saat isi berubah
data/changes/changes.jsonl      log perubahan append-only
data/runs/<tgl>.json            log eksekusi harian per target
```

Berkas `current/` sengaja **tidak memuat timestamp**. Kalau ada, setiap commit
harian akan menghasilkan diff palsu dan riwayat git jadi tidak terbaca.
Waktu pengambilan hidup di `data/runs/`.

Contoh satu baris `changes.jsonl`:

```json
{"date":"2026-08-29","slug":"acme","kind":"price_change",
 "plan_events":[{"type":"price_changed","plan":"Pro",
 "from":{"raw":"$20","amount":20.0},"to":{"raw":"$25","amount":25.0},
 "pct_change":25.0,"direction":"up"}]}
```

---

## Etika dan batas pengambilan data

Ini bukan formalitas. Kalau proyek ini dianggap scraper agresif, asetnya mati
sebelum sempat tumbuh. Aturan berikut ditegakkan di kode, bukan cuma di dokumen:

| Aturan | Ditegakkan di |
| --- | --- |
| `robots.txt` dihormati; yang melarang dilewati | `fetcher.fetch` |
| Pengalihan diikuti satu lompatan sekali; `robots.txt` host tujuan diperiksa dulu | `fetcher._ambil_dengan_izin` |
| robots.txt 5xx/gagal → **tidak** diambil (RFC 9309) | `RobotsCache._load` |
| `Crawl-delay` dipatuhi, minimum 6 detik per host | `HostGate` |
| Maksimum satu permintaan per halaman per hari (juga untuk halaman yang sama dengan slug berbeda) | `run.main_async`, `run.dedupe_by_url` |
| User-Agent menyebut nama proyek + URL kontak | `config.USER_AGENT` |
| 429 / HTTP 4xx → tidak diulang, termasuk oleh run cadangan sore; kembali besok | `fetcher.fetch`, `run._refused_today` |
| Tolak halaman > 6 MB | `config.MAX_BYTES` |

Yang **tidak** ditegakkan kode dan jadi tanggung jawabmu saat menambah target:

- Jangan pernah menambah URL di balik login atau paywall.
- Baca ketentuan layanan situsnya. Yang melarang, jangan dimasukkan.
- Utamakan sumber resmi yang memang dimaksudkan dibaca mesin.
- Situs yang menerbitkan hasilnya nanti **wajib** menautkan balik ke halaman
  harga resmi setiap tool.

`APT_CONTACT_URL` diisi otomatis oleh workflow dengan alamat repo ini. Bot
tanpa alamat kontak yang benar adalah bot yang pantas diblokir.

---

## Menambah target

1. Tambahkan entri di `targets/targets.yaml`.
2. Jalankan workflow **validate-targets** di GitHub Actions (atau
   `python -m scripts.check_targets --only <slug>` dari mesin dengan akses
   internet penuh).
3. Baca kolom catatan:
   - `robots_denied` → **buang targetnya**, jangan diakali.
   - `tidak ada harga di HTML awal` → coba `render: js`, atau cari halaman
     harga alternatif yang statis.
   - `cuma 1 paket terdeteksi` → periksa manual; mungkin butuh adapter.
4. Kalau lolos, commit.

`slug` **tidak boleh diubah** setelah dipakai — mengubahnya memutus riwayat
arsip untuk tool itu. Untuk menonaktifkan target, pakai `enabled: false`,
jangan dihapus.

---

## Menulis adapter

Heuristik generik sengaja dibuat konservatif. Kalau satu situs hasilnya buruk,
tulis adapter — **setelah melihat HTML aslinya**, jangan menebak.

```python
# collector/adapters/cursor.py
from ..extract import Plan, parse_period, parse_price


def extract(soup, raw_html) -> list[Plan]:
    plans = []
    for card in soup.select("[data-testid='pricing-card']"):
        name = card.select_one("h3").get_text(strip=True)
        text = card.get_text(" ", strip=True)
        amount, currency, raw = parse_price(text)
        plans.append(Plan(name=name, price_raw=raw, amount=amount,
                          currency=currency, period=parse_period(text)))
    return plans          # kembalikan [] kalau ragu -> jatuh ke generik
```

Nama berkas = slug dengan `-` diganti `_`. Adapter yang melempar exception
dicatat sebagai error lalu pipeline lanjut memakai ekstraktor generik. **Arsip
tidak pernah berhenti karena adapter patah** — itu aturan desainnya.

Kandidat adapter muncul otomatis di ringkasan run harian, di bagian
"Ekstraksi lemah".

---

## Kenapa hash-nya harus stabil

Halaman harga modern menyisipkan nonce, id acak, dan build hash yang berubah
tiap muat. Kalau hash dihitung dari HTML mentah, setiap hari akan tercatat
sebagai "perubahan" dan arsipnya jadi sampah.

`collector/normalize.py` membuang script, style, svg, banner cookie, lalu
mengganti UUID/hex panjang/timestamp dengan placeholder, dan menghitung hash
dari **teks yang terlihat** saja. Test `tests/test_pipeline.py` memverifikasi
ini: halaman yang sama dengan nonce berbeda **harus** menghasilkan hash
identik, dan perubahan harga sungguhan **harus** mengubahnya.

Kalau kamu menyentuh `normalize.py`, jalankan ulang test itu.

---

## Titik keputusan

- **Bulan 3** — minimal 100 perubahan harga tercatat? Kalau tidak, himpunan
  datanya terlalu statis; ganti target, jangan tambah fitur.
- **Bulan 6** — ada pengunjung yang kembali tanpa disuruh?
- **Bulan 12** — sudah $500/bulan?

Cek progres kapan saja — satu definisi tetap, satu sumber angka:

```bash
python scripts/gate_status.py
```

Jangan menghitung dari label `kind` mentah: label lama (sebelum 03/09/2026)
lebih longgar, dan peristiwa yang terbukti cacat pembaca tercatat di
`data/changes/corrections.jsonl`. `gate_status.py` menangani keduanya.

---

## Lisensi

Kode: MIT (`LICENSE`). Data di `data/`: CC BY 4.0 (`DATA-LICENSE`) — silakan
dipakai, termasuk untuk keperluan komersial, dengan atribusi. Arsip HTML
mentah vendor di `data/raw/` TIDAK ikut dilisensikan: itu milik pemiliknya
masing-masing, disimpan hanya supaya tiap angka bisa diperiksa ulang.
Menjaga datanya terbuka justru yang membuatnya jadi rujukan. Situs publiknya
tanpa iklan, tanpa tautan afiliasi, dan tanpa pelacakan.
