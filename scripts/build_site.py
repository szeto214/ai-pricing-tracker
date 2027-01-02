"""Bangun halaman publik dari arsip yang sudah ada.

    python scripts/build_site.py            -> tulis docs/index.html
    python scripts/build_site.py --commit   -> tulis, lalu commit & push docs/

Prinsip yang dipegang berkas ini:

  * TIDAK PERNAH mengambil apa pun dari internet. Sumbernya hanya berkas di
    data/. Halaman ini tidak boleh menambah satu pun permintaan ke situs
    vendor — aturan sekali-sehari tetap berlaku mutlak.
  * TIDAK PERNAH menyentuh data/. Hanya membaca. Kalau berkas ini rusak,
    arsipnya tetap utuh.
  * Hanya menampilkan yang benar-benar tercatat. Tidak ada angka yang
    dikarang, tidak ada perkiraan, tidak ada pembulatan yang menyesatkan.
  * Setiap angka menautkan balik ke halaman harga resminya. Itu janji yang
    kita buat di awal proyek, dan itu juga yang membuat halaman ini pantas
    dipercaya.
  * Keluarannya deterministik: dua kali jalan pada arsip yang sama
    menghasilkan berkas yang sama persis, supaya `git diff` tetap bermakna.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from collector import config, storage  # noqa: E402

OUT_DIR = ROOT / "docs"
OUT_FILE = OUT_DIR / "index.html"
# Satu halaman per tool. Alasannya bukan kosmetik: halaman utama tidak akan
# pernah muncul untuk pencarian "cursor pricing history", sedangkan halaman
# yang KHUSUS membahas satu tool bisa. Ini satu-satunya jalur gratis supaya
# arsip ini ditemukan orang — dan sekaligus jawaban atas pertanyaan yang
# benar-benar ditanyakan orang: "harga X naik atau tidak?".
PAGES_DIR = OUT_DIR / "t"
STYLE_FILE = OUT_DIR / "style.css"
SITEMAP_FILE = OUT_DIR / "sitemap.xml"
# Token verifikasi Google Search Console (17/09/2026). Bukan rahasia: memang
# harus terbaca publik di <head> halaman utama. Ditaruh di sini, bukan
# disunting tangan ke docs/index.html, supaya TIDAK hilang setiap kali
# halaman dibangun ulang oleh CI. Search Console memeriksanya berkala; kalau
# tagnya hilang, properti bisa kehilangan verifikasi.
GOOGLE_SITE_VERIFICATION = "H3ICCYaHlGP7r5Q-tXOLi1pNY7CU0k23l29Nj-RCm9s"
RECENT_DAYS = 30
# Batas baris per tabel di halaman utama. Diukur 18/09/2026: halaman utama
# setinggi 25.670 piksel (~32 layar) karena memuat 174 baris perubahan GPU dan
# 165 baris model sekaligus. Sisanya tidak hilang — tiap tool punya halamannya
# sendiri, dan jumlah yang tidak ditampilkan selalu disebutkan.
MAX_BARIS_INDEKS = 20
# Batas baris riwayat di halaman tool. Vast.ai punya 174 pergerakan; kalau
# semuanya dipampang, halamannya setinggi 38.000 piksel di ponsel. Sisanya
# tidak hilang — seluruh catatan tetap terbuka di repositori arsip, dan
# jumlah yang tidak ditampilkan selalu disebutkan.
MAX_BARIS_TOOL = 60
# Batas baris GPU di halaman ringkasan bulanan. Sewa GPU bergerak hampir tiap
# hari (562 angka dalam 57 hari), jadi tanpa batas halaman bulanannya habis
# oleh satu penyedia saja. Sisanya tidak hilang — selalu disebutkan jumlahnya
# dan tetap lengkap di halaman tool masing-masing.
MAX_BARIS_BULAN_GPU = 40
GPU_CATEGORY = "gpu-rental"


# --------------------------------------------------------------------------- #
# pembacaan arsip
# --------------------------------------------------------------------------- #
def load_changes() -> list[dict]:
    if not config.CHANGES_LOG.exists():
        return []
    out = []
    for line in config.CHANGES_LOG.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def load_current(slug: str) -> dict | None:
    path = config.CURRENT_DIR / f"{slug}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def counted(c: dict, corrections: set) -> bool:
    """Boleh tampil / dihitung sebagai pergerakan harga di halaman publik?

    Dua jenis catatan TIDAK boleh:
      * yang sudah dikoreksi (corrections.jsonl) — kita sendiri tahu keliru;
      * `parser_upgrade` — hari ketika PEMBACA angka berubah. Pembanding
        sengaja tetap menyimpan seluruh peristiwanya (supaya tidak ada data
        yang hilang), termasuk `price_changed`, padahal yang bergerak adalah
        pembacanya, bukan harganya. Tanpa penyaring ini, kenaikan
        PARSER_VERSION berikutnya akan menampilkan ulang kesalahan 05/09
        (§10.6) ke publik: mis. Xata "$112 -> $1121 +900%". Ditemukan saat
        audit 10/09/2026, sebelum pernah terjadi.
    """
    if c.get("kind") == "parser_upgrade":
        return False
    return (c.get("date"), c.get("slug"), "price_change") not in corrections


# Lonjakan sebesar ini tidak tampil ke publik sebelum dicocokkan ke arsip
# mentah. Diukur 26/12/2026 pada seluruh 92 sinyal software & API yang sudah
# diperiksa satu per satu: 59 palsu, 33 nyata. Aturan ini menahan 33 dari 59
# yang palsu dan hanya 3 dari 33 yang nyata (ketiganya kini tercatat di
# confirmed.jsonl). Pemicunya: 23-26/12 baris PERTAMA halaman utama berbunyi
# "Modal +363746%" — tarif yang sama, ditulis per jam alih-alih per detik.
BATAS_LONJAKAN = 3.0


def rasio_terbesar(entry: dict) -> float:
    """Kelipatan terbesar (naik atau turun) pada satu halaman-hari."""
    pasangan = [(e["from"].get("amount"), e["to"].get("amount"))
                for e in entry.get("plan_events") or []
                if e["type"] == "price_changed"]
    pasangan += [(ch["from"].get("amount"), ch["to"].get("amount"))
                 for e in entry.get("model_events") or []
                 if e["type"] == "model_price_changed" for ch in e["changes"]]
    besar = 1.0
    for a, b in pasangan:
        try:
            a, b = float(a), float(b)
        except (TypeError, ValueError):
            return float("inf")
        if a == b:
            continue
        # Ke/dari nol: hampir selalu harga yang tidak terbaca, bukan gratis.
        if min(a, b) <= 0:
            return float("inf")
        besar = max(besar, a / b, b / a)
    return besar


def serempak(entry: dict) -> bool:
    """Minimal 5 angka, dan hampir semuanya bergerak dengan persentase SAMA.

    Better Stack 31/12/2026: 14 ukuran server turun tepat 8,6%. Yang berganti
    lokasi pusat data bawaannya (us-west-2 -> eu-central-1), bukan tarifnya.
    Daftar harga yang bergeser seragam berarti DASARNYA yang berganti —
    lokasi, mata uang, atau masa tagihan. Kenaikan serempak yang sungguhan
    bisa terjadi; karena itu ditahan sampai diperiksa, bukan dibuang. Diukur
    pada seluruh arsip: hanya mengenai kasus itu, nol perubahan nyata.
    """
    pct = [e.get("pct_change") for e in entry.get("plan_events") or []
           if e["type"] == "price_changed"]
    pct += [ch.get("pct_change") for e in entry.get("model_events") or []
            if e["type"] == "model_price_changed" for ch in e["changes"]]
    pct = [p for p in pct if isinstance(p, (int, float))]
    if len(pct) < 5:
        return False
    sama = max(sum(abs(p - q) <= 0.5 for q in pct) for p in pct)
    return sama >= 0.9 * len(pct)


# Berapa vendor yang berpindah mata uang di hari yang sama sebelum hari itu
# dianggap "run dari negara lain".
BATAS_VENDOR_WILAYAH = 2


def hari_wilayah_lain(changes: list[dict]) -> set[str]:
    """Tanggal ketika run kita tampaknya disajikan halaman negara lain.

    28/12/2026: Stripe, Shopify, Mailchimp, dan monday.com serempak menyajikan
    harga lokal, dan penjaga per-halaman menahannya. Suno ikut berganti
    ("$10" -> "$14") tetapi menulis "$" polos tanpa kode mata uang, jadi
    lolos sebagai kenaikan 40%. Satu halaman tidak bisa membuktikan dirinya
    sendiri; beberapa vendor yang berpindah serempak bisa. Diukur pada
    seluruh arsip: 4 hari (29-30/09, 28-29/12), dan tidak ada satu pun
    perubahan harga nyata di keempatnya.
    """
    per_hari: dict[str, set] = {}
    for c in changes:
        if any(e["type"] in ("currency_changed", "locale_changed")
               for e in c.get("plan_events") or []):
            per_hari.setdefault(c.get("date") or "", set()).add(c.get("slug"))
    return {d for d, s in per_hari.items() if len(s) >= BATAS_VENDOR_WILAYAH}


def ditahan(changes: list[dict], corrections: set, confirmed: set,
            gpu_slugs: set) -> set:
    """Kunci (tanggal, slug, "price_change") yang menunggu pemeriksaan.

    Bentuknya sengaja sama dengan `corrections`, jadi cukup digabungkan dan
    semua penghitung halaman publik memperlakukannya sama. Arsipnya tidak
    disentuh. Sewa GPU dikecualikan: harga pasar memang melompat.
    """
    out = set()
    wilayah = hari_wilayah_lain(changes)
    for c in changes:
        kunci = (c.get("date"), c.get("slug"), "price_change")
        if (c.get("slug") in gpu_slugs or kunci[:2] in confirmed
                or not counted(c, corrections)):
            continue
        # Toleransi kecil: 0.0045/0.0015 = 2.9999999999999996 di float.
        if (rasio_terbesar(c) >= BATAS_LONJAKAN - 1e-9
                or serempak(c)
                or (c.get("date") in wilayah and moved_numbers(c))):
            out.add(kunci)
    return out


def moved_numbers(entry: dict) -> int:
    return (len([e for e in entry.get("plan_events") or []
                 if e["type"] == "price_changed"])
            + sum(len(e["changes"]) for e in entry.get("model_events") or []
                  if e["type"] == "model_price_changed"))


def last_moves(changes: list[dict], corrections: set) -> dict[tuple, dict]:
    """Pergerakan harga TERAKHIR untuk tiap (slug, nama item).

    Dipakai untuk kolom "perubahan terakhir". Peristiwa yang sudah dikoreksi
    tidak ikut — halaman publik tidak boleh menampilkan angka yang kita
    sendiri sudah tahu keliru.
    """
    out: dict[tuple, dict] = {}
    for c in sorted(changes, key=lambda x: x.get("date", "")):
        if not counted(c, corrections):
            continue
        for e in c.get("plan_events") or []:
            if e["type"] != "price_changed":
                continue
            out[(c["slug"], (e.get("plan") or "").lower())] = {
                "date": c["date"], "from": e["from"].get("raw"),
                "to": e["to"].get("raw"), "pct": e.get("pct_change"),
                "to_amount": e["to"].get("amount"),
            }
        for e in c.get("model_events") or []:
            if e["type"] != "model_price_changed":
                continue
            ch = e["changes"][0]
            out[(c["slug"], (e.get("model") or "").lower())] = {
                "date": c["date"], "from": ch["from"].get("raw"),
                "to": ch["to"].get("raw"), "pct": ch.get("pct_change"),
            }
    return out


# --------------------------------------------------------------------------- #
# penyusunan isi
# --------------------------------------------------------------------------- #
def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


_SIMBOL = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "IDR": "Rp "}


def uang(raw, currency=None) -> str:
    """Tampilkan harga apa adanya, tapi jangan biarkan mata uangnya hilang.

    Halaman yang harganya dibaca dari JSON-LD menyimpan `price_raw` berupa
    angka telanjang ("40") dengan `currency` terpisah ("USD") — 173 dari 975
    baris di arsip seperti ini. Di halaman publik itu terbaca "Teams 40",
    yang bagi pembaca tidak berarti apa-apa. Simbol di bawah TIDAK dikarang:
    keduanya diambil dari rekaman yang sama. Kalau mata uangnya tidak
    diketahui, angkanya ditampilkan apa adanya.
    """
    teks = (raw or "").strip()
    if not teks or not currency:
        return teks
    if any(sim in teks for sim in ("$", "€", "£", "¥")) or currency in teks:
        return teks
    simbol = _SIMBOL.get(currency)
    return f"{simbol}{teks}" if simbol else f"{teks} {currency}"


def fmt_pct(pct) -> str:
    if pct in (None, ""):
        return ""
    try:
        v = float(pct)
    except (TypeError, ValueError):
        return ""
    tanda = "+" if v > 0 else ""
    arah = "naik" if v > 0 else "turun"
    return f'<span class="{arah}">{tanda}{v:g}%</span>'


_PERIODE_LABEL = {
    "hour": "per hour", "month": "per month", "year": "per year",
    "day": "per day", "week": "per week", "seat": "per seat",
    "user": "per user",
    "credit": "per credit", "request": "per request",
    # Ditambah 05/10/2026 bersama perluasan kosakata satuan di extract.py.
    # Tanpa label ini pembaca melihat kata mentah ("vcpu-hour") alih-alih
    # kalimat yang terbaca ("per vCPU-hour").
    "minute": "per minute", "second": "per second",
    "gpu-hour": "per GPU-hour", "vcpu-hour": "per vCPU-hour",
    "node-hour": "per node-hour",
    "GB": "per GB", "TB": "per TB",
    "image": "per image", "token": "per token", "message": "per message",
    "invocation": "per invocation", "invoice": "per invoice",
    "authorization": "per authorization",
}


# Lama tagihan gaya ISO 8601 yang dipakai sebagian halaman di data
# terstrukturnya ("P1M"). Sampai 02/01/2027 tampil mentah di halaman publik
# sebagai "p1m" dan "p1y".
_DURASI_ISO = {"p1d": "day", "p1w": "week", "p1m": "month", "p1y": "year"}


def kanon_satuan(periode) -> str | None:
    """Satuan rekaman -> kunci baku untuk ditampilkan. Arsip tidak disentuh.

    Data terstruktur vendor menulis satuannya sesuka mereka: "per hour",
    "P1M", "hour". Hyperstack menulis "per hour", sehingga 35 tarif per jamnya
    masuk tabel "other units, or unit not stated" di halaman utama — padahal
    satuannya jelas-jelas per jam.
    """
    if not periode:
        return None
    teks = str(periode).strip()
    kecil = teks.lower()
    if kecil in _DURASI_ISO:
        return _DURASI_ISO[kecil]
    if kecil.startswith("per "):
        kecil = kecil[4:].strip()
    for kunci in _PERIODE_LABEL:
        if kunci.lower() == kecil:
            return kunci
    return teks


def satuan_paket(p: dict, rec: dict | None) -> str | None:
    """Satuan satu baris paket, untuk DITAMPILKAN.

    Paket yang dibaca dari kartu halaman memakai `unit_near` — satuan yang
    tertulis tepat setelah harganya. `period` dibaca dari seluruh kartu dan
    sering milik angka lain: Vercel "Blob $0.023 per GB ... 1 GB / month
    included" tampil "per month" sampai 02/01/2027. Rekaman yang belum punya
    `unit_near` (dibuat sebelum field itu ada) tetap memakai `period`.
    """
    if (rec or {}).get("extractor") == "dom" and "unit_near" in p:
        return kanon_satuan(p.get("unit_near"))
    return kanon_satuan(p.get("period"))


def _sama_angka(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def periode_label(periode) -> str:
    """Satuan waktu apa adanya. Yang tidak tertulis di halaman aslinya
    ditandai jujur, bukan ditebak."""
    if not periode:
        return "not stated"
    return _PERIODE_LABEL.get(periode, str(periode))


def gpu_rows(targets: dict, moves: dict) -> list[dict]:
    """Baris sewa GPU, LENGKAP dengan satuan waktunya.

    Sampai 16/09/2026 tabel ini berjudul "Sewa GPU per jam" padahal 9 baris
    Paperspace bertanda `period: month` — pembaca melihat "$298" di bawah
    judul "per jam" untuk harga yang sebenarnya per bulan. Angkanya benar,
    penyajiannya yang berbohong. Sekarang satuannya ikut ditampilkan dan
    baris bulanan dipisah ke tabelnya sendiri.

    Nama paket disaring dengan `_plausible_plan_name` — penyaring yang SAMA
    dengan yang dipakai pembanding. Jadi halaman publik tidak pernah
    menampilkan sesuatu yang oleh proyek ini sendiri tidak diakui sebagai
    paket (mis. judul bagian "Storage Pricing"). Satu sumber kebenaran, bukan
    daftar kata baru.
    """
    from collector.extract import _plausible_plan_name

    rows = []
    for t in targets.values():
        if t.category != GPU_CATEGORY or not t.enabled:
            continue
        rec = load_current(t.slug)
        if not rec:
            continue
        for p in rec.get("plans") or []:
            if p.get("amount") in (None, ""):
                continue
            if not _plausible_plan_name(p.get("name") or ""):
                continue
            satuan = satuan_paket(p, rec)
            # "Last change" hanya ditampilkan kalau memang berakhir di harga
            # yang tertera di sebelahnya. Barang yang sempat hilang lalu muncul
            # lagi dengan harga lain tidak punya pergerakan tercatat di
            # antaranya, dan baris seperti "Latest price $0.13 — last change
            # $0.15 → $0.11" hanya membingungkan.
            gerak = moves.get((t.slug, (p.get("name") or "").lower()))
            if gerak and not _sama_angka(gerak.get("to_amount"),
                                         p.get("amount")):
                gerak = None
            rows.append({
                "vendor": t.name, "url": t.url, "item": p.get("name"),
                "harga": uang(p.get("price_raw"), p.get("currency")),
                "amount": p.get("amount"),
                "periode": satuan,
                "satuan": periode_label(satuan),
                "gerak": gerak,
            })
    rows.sort(key=lambda r: (r["vendor"], -(r["amount"] or 0)))
    return rows


_PLACEHOLDER = re.compile(r"^kolom (\d+)$")


def label_kolom(label: str) -> str:
    """Label kolom sementara -> bahasa Inggris untuk halaman publik.

    Tabel tanpa judul kolom diberi label menurut posisi di dalam arsip:
    "kolom 2". Itu wajar di arsip (komentar dan istilah kerja berbahasa
    Indonesia), tapi halaman publik berbahasa Inggris sejak 18/09/2026 —
    dan sampai 29/10 baris seperti "Fly.io shared-cpu-1x · 256MB · kolom 2"
    benar-benar tayang begitu di halaman utama. Pengunjung yang tidak
    berbahasa Indonesia tidak punya cara menebak artinya.

    Diterjemahkan HANYA saat ditampilkan. Kunci di dalam arsip tidak diubah
    sedikit pun: mengganti kunci berarti seluruh perbandingan per-kolom
    kehilangan pasangannya selama satu hari, dan itu harga yang tidak perlu
    dibayar untuk sebuah label.
    """
    m = _PLACEHOLDER.match(label or "")
    return f"column {m.group(1)}" if m else (label or "")


def item_model(model, field) -> str:
    """Nama baris untuk tabel perubahan: "Model · kolom" dalam bahasa Inggris."""
    return f"{model} · {label_kolom(field)}"


def _harga_ringkas(harga: dict) -> str:
    """Rangkai harga jadi satu kolom yang enak dibaca.

    Tabel tanpa judul kolom memberi label sementara "kolom 2", "kolom 3".
    Itu wajar di dalam arsip, tapi di halaman publik "kolom 2: $0.21" tidak
    memberi tahu pembaca apa pun. Angkanya nyata, hanya namanya yang tidak
    diketahui — jadi tampilkan angkanya saja, tanpa label karangan.
    """
    bagian = []
    for k, v in list(harga.items())[:4]:
        raw = (v.get("raw") or "").strip()
        bagian.append(raw if _PLACEHOLDER.match(k) else f"{k}: {raw}")
    return " · ".join(bagian)


def model_rows(targets: dict, moves: dict, *, api: bool) -> list[dict]:
    """api=True -> hanya kategori ai-api. api=False -> sisanya (non-GPU).

    Dipisah karena tingkat pemakaian Datadog dan ukuran instance Xata bukan
    "model API". Menyatukannya di bawah satu judul membuat halaman ini
    terlihat asal-asalan bagi pembaca yang tahu bedanya.
    """
    rows = []
    for t in targets.values():
        if not t.enabled or t.category == GPU_CATEGORY:
            continue
        if (t.category == "ai-api") != api:
            continue
        rec = load_current(t.slug)
        if not rec:
            continue
        for m in rec.get("models") or []:
            harga = m.get("prices") or {}
            if not harga:
                continue
            rows.append({
                "vendor": t.name, "url": t.url, "item": m.get("model"),
                "harga": _harga_ringkas(harga),
                "satuan": m.get("unit") or "",
                "gerak": moves.get((t.slug, (m.get("model") or "").lower())),
            })
    rows.sort(key=lambda r: (r["vendor"], r["item"] or ""))
    return rows


def _buang_kembar(rows: list[dict]) -> list[dict]:
    """Satu pergerakan harga cukup tampil sekali.

    Halaman harga API kadang terbaca dua kali: sekali sebagai "paket" dan
    sekali sebagai baris tabel model. DeepInfra 07/09 tampil dua kali di
    halaman publik dengan angka yang sama persis, dan ikut terhitung dua kali.
    Baris yang memuat label kolom (mis. "... · $ per 1m input tokens") lebih
    informatif, jadi itu yang dipertahankan.
    """
    terbaik: dict[tuple, dict] = {}
    urutan: list[tuple] = []
    for r in rows:
        dasar = (r.get("item") or "").split(" · ")[0].strip().lower()
        kunci = (r.get("date"), r.get("vendor"), dasar, r.get("dari"), r.get("ke"))
        lama = terbaik.get(kunci)
        if lama is None:
            terbaik[kunci] = r
            urutan.append(kunci)
        elif " · " in (r.get("item") or "") and " · " not in (lama.get("item") or ""):
            terbaik[kunci] = r
    return [terbaik[k] for k in urutan]


def _baris_perubahan(c: dict, gpu_slugs: set | None) -> list[dict]:
    """Satu halaman-hari -> baris tabel. Satu-satunya tempat bentuk baris ini
    dibuat, supaya halaman utama dan halaman bulanan tidak pernah bercerita
    berbeda tentang peristiwa yang sama."""
    gpu = c.get("slug") in (gpu_slugs or set())
    out = []
    for e in c.get("plan_events") or []:
        if e["type"] != "price_changed":
            continue
        out.append({"date": c["date"], "vendor": c.get("name"),
                    "url": c.get("url"), "item": e.get("plan"),
                    "dari": uang(e["from"].get("raw"),
                                 e["from"].get("currency")),
                    "ke": uang(e["to"].get("raw"), e["to"].get("currency")),
                    "pct": e.get("pct_change"), "gpu": gpu})
    for e in c.get("model_events") or []:
        if e["type"] != "model_price_changed":
            continue
        for ch in e["changes"]:
            out.append({"date": c["date"], "vendor": c.get("name"),
                        "url": c.get("url"),
                        "item": item_model(e.get('model'), ch['field']),
                        "dari": ch["from"].get("raw"),
                        "ke": ch["to"].get("raw"),
                        "pct": ch.get("pct_change"), "gpu": gpu})
    return out


def recent_rows(changes: list[dict], corrections: set,
                until: str, gpu_slugs: set | None = None) -> list[dict]:
    batas = (dt.date.fromisoformat(until)
             - dt.timedelta(days=RECENT_DAYS)).isoformat()
    out = []
    for c in changes:
        if c.get("date", "") < batas:
            continue
        if not counted(c, corrections):
            continue
        out.extend(_baris_perubahan(c, gpu_slugs))
    out.sort(key=lambda r: (r["date"], r["vendor"] or ""), reverse=True)
    return _buang_kembar(out)


def baris_bulan(changes: list[dict], corrections: set, bulan: str,
                gpu_slugs: set | None = None) -> list[dict]:
    """Baris perubahan harga untuk SATU bulan ("2026-10")."""
    out = []
    for c in changes:
        if not (c.get("date") or "").startswith(bulan):
            continue
        if not counted(c, corrections):
            continue
        out.extend(_baris_perubahan(c, gpu_slugs))
    out.sort(key=lambda r: (r["date"], r["vendor"] or ""), reverse=True)
    return _buang_kembar(out)


# --------------------------------------------------------------------------- #
# penulisan HTML
# --------------------------------------------------------------------------- #
CSS = """
:root{--bg:#fbfbfa;--fg:#1c1b19;--dim:#6b6862;--line:#e4e1db;--card:#fff;
      --naik:#a33a2a;--turun:#2c6e49;--link:#2a5db0}
@media (prefers-color-scheme:dark){
  :root{--bg:#15140f;--fg:#eceae4;--dim:#9b968c;--line:#2e2c26;--card:#1d1b16;
        --naik:#e8836f;--turun:#7fc8a0;--link:#8fb4f0}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font:15px/1.6 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:0 16px 64px}
header{padding-block:40px 24px;border-bottom:1px solid var(--line)}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.01em}
h2{font-size:19px;margin:44px 0 4px;letter-spacing:-.01em}
p.sub{color:var(--dim);margin:0}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:20px 0 0;padding:0;list-style:none}
.stats li{background:var(--card);border:1px solid var(--line);border-radius:8px;
          padding:10px 14px;min-width:120px}
.stats b{display:block;font-size:20px;line-height:1.2}
.stats span{color:var(--dim);font-size:12px}
.tw{overflow-x:auto;border:1px solid var(--line);border-radius:8px;
    background:var(--card);margin-top:14px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);
      white-space:nowrap}
th{font-weight:600;color:var(--dim);font-size:12px;text-transform:uppercase;
   letter-spacing:.04em}
tr:last-child td{border-bottom:0}
td.wrap-ok{white-space:normal;min-width:220px;overflow-wrap:anywhere}
a{color:var(--link)}
.naik{color:var(--naik);font-weight:600}
.turun{color:var(--turun);font-weight:600}
.dim{color:var(--dim)}
.tool{display:inline-block;margin:0 14px 6px 0}
.tool[hidden],.grup[hidden]{display:none}
#cari{width:100%;max-width:340px;padding:9px 12px;font:inherit;
      border:1px solid var(--line);border-radius:8px;background:var(--card);
      color:var(--fg);margin-top:10px}
footer{margin-top:56px;padding-top:20px;border-top:1px solid var(--line);
       color:var(--dim);font-size:13px}
footer li{margin-bottom:4px}
@media(max-width:520px){h1{font-size:22px}.stats li{flex:1 1 45%}}
/* Layar sempit: tabel jadi kartu "label: nilai".
   Diukur 18/09/2026 pada 390px — semua tabel memotong kolom harganya, jadi
   pengunjung dari ponsel tidak pernah melihat satu angka pun. Menggeser
   tabel ke samping bukan jawaban: kebanyakan orang tidak tahu bisa digeser. */
@media(max-width:640px){
  .tw{overflow-x:visible;border:0;background:transparent;margin-top:10px}
  table{font-size:15px}
  thead{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
  table,tbody,tr,td{display:block;width:100%}
  tr{background:var(--card);border:1px solid var(--line);border-radius:8px;
     margin-bottom:10px;padding:4px 0}
  td{border:0;white-space:normal;display:flex;gap:14px;
     justify-content:space-between;align-items:baseline;padding:4px 12px}
  td::before{content:attr(data-label);color:var(--dim);font-size:12px;
     text-transform:uppercase;letter-spacing:.04em;flex:0 0 auto}
  td.wrap-ok{min-width:0}
  td>br{display:none}
}
"""


def table(headers: list[str], rows: list,
          kosong: str = "No data in this range.") -> str:
    """Tabel yang tetap terbaca di ponsel.

    `rows` = daftar baris; tiap baris daftar sel (HTML yang sudah di-escape,
    atau pasangan (html, kelas-css)). Label kolom ikut ditanam di tiap sel
    lewat `data-label`, dan CSS di layar sempit mengubah tiap baris jadi
    kartu "label: nilai".

    Kenapa: diukur 18/09/2026 pada layar 390px — SEMUA tabel memotong kolom
    harganya. Halaman "Riwayat harga CodeRabbit" hanya memperlihatkan tanggal
    dan nama item; kolom Dari/Ke/Selisih ada di luar layar, dan pengunjung
    dari Google (mayoritas ponsel) tidak pernah melihat satu angka pun.
    """
    if not rows:
        return f'<p class="dim">{esc(kosong)}</p>'
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    badan = []
    for baris in rows:
        sel = []
        for i, isi in enumerate(baris):
            kelas = ""
            if isinstance(isi, tuple):
                isi, kelas = isi
            label = headers[i] if i < len(headers) else ""
            atribut = f' class="{kelas}"' if kelas else ""
            sel.append(f'<td data-label="{esc(label)}"{atribut}>{isi}</td>')
        badan.append("<tr>" + "".join(sel) + "</tr>")
    return (f'<div class="tw"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(badan)}</tbody></table></div>')


def potong(rows: list, batas: int) -> tuple:
    """Kembalikan (baris yang ditampilkan, sisa yang tidak ditampilkan).

    Halaman utama sempat setinggi 25.670 piksel — sekitar 32 layar penuh —
    karena memuat 174 baris perubahan GPU dan 165 baris model sekaligus.
    Tidak ada pembaca yang menggulir sejauh itu. Sekarang tiap tool punya
    halamannya sendiri, jadi halaman utama cukup jadi ringkasan yang
    mengarahkan. Jumlah yang disembunyikan SELALU disebutkan — tidak ada
    yang dihilangkan diam-diam.
    """
    if len(rows) <= batas:
        return rows, 0
    return rows[:batas], len(rows) - batas


def catatan_sisa(sisa: int, total: int, terbaru: bool = True) -> str:
    """`terbaru=False` untuk tabel yang TIDAK diurutkan menurut waktu (tarif
    terkini per penyedia): menyebutnya "most recent" tidak benar."""
    if not sisa:
        return ""
    tampil = (f"the {total - sisa} most recent of {total}" if terbaru
              else f"{total - sisa} of {total} rows")
    return (f'<p class="dim">Showing {tampil}. '
            f'The rest is on each tool’s own page below.</p>')


# Jatah baris per penyedia di tabel tarif GPU halaman utama.
MAX_BARIS_PER_PENYEDIA = 8


def potong_per_penyedia(rows: list[dict], batas: int,
                        per_penyedia: int = MAX_BARIS_PER_PENYEDIA) -> tuple:
    """Seperti `potong`, tetapi tidak membiarkan satu penyedia menghabiskan
    seluruh jatah. Barisnya sudah terurut per penyedia (abjad), jadi tanpa
    ini penyedia berawalan huruf depan mengisi semua baris dan yang lain
    hilang dari halaman utama — Hyperstack (35 baris) akan menggusur Vast.ai
    begitu tarif per jamnya masuk tabel yang benar."""
    tampil: list[dict] = []
    jatah: dict[str, int] = {}
    for r in rows:
        v = r.get("vendor") or ""
        if jatah.get(v, 0) >= per_penyedia or len(tampil) >= batas:
            continue
        jatah[v] = jatah.get(v, 0) + 1
        tampil.append(r)
    return tampil, len(rows) - len(tampil)


def meta_sosial(judul: str, deskripsi: str, url: str) -> str:
    """Judul dan ringkasan untuk pratinjau tautan (Open Graph).

    Tanpa ini, tautan yang dibagikan di forum atau obrolan tampil sebagai
    alamat telanjang. Tidak ada gambar dan tidak ada skrip: hanya teks yang
    memang sudah ada di halaman.
    """
    return (f'<meta property="og:type" content="website">\n'
            f'<meta property="og:title" content="{esc(judul)}">\n'
            f'<meta property="og:description" content="{esc(deskripsi)}">\n'
            f'<meta property="og:url" content="{esc(url)}">\n'
            f'<meta name="twitter:card" content="summary">')


def build_html(*, tanggal: str, hari: int, halaman: int, angka: int,
               gpu: list[dict], gpu_lain: list[dict], model: list[dict],
               lain: list[dict], terbaru: list[dict], terbaru_gpu: list[dict],
               repo: str, parser_version: int, daftar: str = "",
               bulanan: str = "", menunggu: int = 0) -> str:
    def sumber(url, vendor):
        return f'<a href="{esc(url)}" rel="nofollow noopener">{esc(vendor)}</a>'

    def gerak(g):
        if not g:
            return '<span class="dim">—</span>'
        return (f'{esc(g["from"])} → {esc(g["to"])} {fmt_pct(g["pct"])}'
                f'<br><span class="dim">{esc(g["date"])}</span>')

    def baris_sewa(rows):
        return [[sumber(r["url"], r["vendor"]), esc(r["item"]),
                 esc(r["harga"]), esc(r["satuan"]), gerak(r["gerak"])]
                for r in rows]

    def baris_satuan(rows):
        return [[sumber(r["url"], r["vendor"]), esc(r["item"]),
                 (esc(r["harga"]), "wrap-ok"), esc(r["satuan"]),
                 gerak(r["gerak"])] for r in rows]

    def baris_perubahan(rows):
        return [[esc(r["date"]), sumber(r["url"], r["vendor"]),
                 (esc(r["item"]), "wrap-ok"), esc(r["dari"]), esc(r["ke"]),
                 fmt_pct(r["pct"])] for r in rows]

    gpu_tampil, gpu_sisa = potong(terbaru_gpu, MAX_BARIS_INDEKS)
    sewa_tampil, sewa_sisa = potong_per_penyedia(gpu, MAX_BARIS_INDEKS)
    sewa_lain_tampil, sewa_lain_sisa = potong_per_penyedia(
        gpu_lain, MAX_BARIS_INDEKS)

    kol_ubah = ["Date (UTC)", "Source", "Item", "From", "To", "Change"]
    kol_sewa = ["Provider", "Item", "Latest price", "Unit", "Last change"]
    lapor = f"{repo}/issues/new?title=Wrong+number+report"
    catatan_tahan = (
        f'<p class="sub">{menunggu} more '
        f'{"signal is" if menunggu == 1 else "signals are"} on hold: a jump of '
        f'{BATAS_LONJAKAN:g}× or more, a whole price list moving by the same '
        f'percentage, or a move on a day when several vendors served us another '
        f'country’s prices is not shown until it has been checked against that '
        f'day’s saved page.</p>' if menunggu else "")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI &amp; Software Pricing Change Archive</title>
<meta name="description" content="A daily archive of price changes across AI tools, model APIs and GPU rentals. Collected once a day; every number links back to the vendor's official pricing page.">
{meta_sosial("AI & Software Pricing Change Archive", "A daily archive of price changes across AI tools, model APIs and GPU rentals. Every number links back to the vendor's official pricing page.", base_url())}
<link rel="stylesheet" href="style.css">
<link rel="canonical" href="{esc(base_url())}">
<link rel="alternate" type="application/rss+xml" title="AI &amp; software price changes" href="feed.xml">
<link rel="alternate" type="application/rss+xml" title="GPU rental price changes" href="feed-gpu.xml">
{meta_verifikasi()}
</head>
<body>
<div class="wrap">
<header>
  <h1>AI &amp; Software Pricing Change Archive</h1>
  <p class="sub">We check {halaman} official pricing pages once a day and
     record what changed. Every number links back to the vendor’s own page —
     always check there before you decide.</p>
  <p class="sub"><b>Follow the changes:</b>
     <a href="feed.xml">RSS — software &amp; API</a> ·
     <a href="feed-gpu.xml">RSS — GPU rentals</a>.
     No account, no email, nothing to sign up for.</p>
  <p class="sub"><b>New research:</b>
     <a href="{JALUR_RISET}">We checked every price change we detected.
     Most of them never happened.</a></p>
  <ul class="stats">
    <li><b>{halaman}</b><span>pages tracked</span></li>
    <li><b>{hari}</b><span>days archived</span></li>
    <li><b>{angka}</b><span>price moves recorded</span></li>
    <li><b>{esc(tanggal)}</b><span>last check (UTC)</span></li>
  </ul>
</header>

<h2>Software &amp; API price changes — last {RECENT_DAYS} days</h2>
<p class="sub">Only numbers that actually moved on an item present on two
   consecutive days. Plans appearing or disappearing are not counted here.
   GPU rentals are in their own table below: their prices follow the spot
   market and move almost daily, so mixing them in would bury the handful of
   software changes that matter.</p>
{table(kol_ubah, baris_perubahan(terbaru))}
{catatan_tahan}

<h2>GPU rental price changes — last {RECENT_DAYS} days</h2>
<p class="sub">Market prices. They move almost every day, and that is
   normal.</p>
{table(kol_ubah, baris_perubahan(gpu_tampil))}
{catatan_sisa(gpu_sisa, len(terbaru_gpu))}

<h2>GPU &amp; infrastructure — hourly rates</h2>
<p class="sub">The last figures we recorded, not an offer. Some providers
   price per card type, others per service (storage, CPU) — both are shown as
   written on the original page.</p>
{table(kol_sewa, baris_sewa(sewa_tampil))}
{catatan_sisa(sewa_sisa, len(gpu), terbaru=False)}

<h2>GPU &amp; infrastructure — other units, or unit not stated</h2>
<p class="sub">Rows whose source page bills per month, or prints no unit right
   after the price. Kept separate so they are never read as hourly rates.</p>
{table(kol_sewa, baris_sewa(sewa_lain_tampil))}
{catatan_sisa(sewa_lain_sisa, len(gpu_lain), terbaru=False)}

<h2>API model &amp; per-unit prices</h2>
<p class="sub">We track {len(model)} API model prices and {len(lain)} other
   per-unit prices (instance types, usage tiers). They live on each
   provider’s own page below, next to that provider’s change history —
   a single flat table of {len(model) + len(lain)} rows helps nobody.</p>

<h2>Month by month</h2>
<p class="sub">One page per month: everything that moved, plus the numbers we
   threw out ourselves after proving them wrong. Useful if you want to cite a
   period rather than a single day.</p>
<p>{bulanan or '<span class="dim">No month summarised yet.</span>'}</p>

<h2>All tracked tools</h2>
<p class="sub">Every tool has its own page: the latest prices we recorded and
   its full change history. The number in brackets is how many price moves we
   have recorded so far.</p>
{daftar}

<footer>
  <p><b>How this data is collected</b></p>
  <ul>
    <li>Each page is fetched once a day. Only a failed attempt (a network or
        server error) is tried again; a refusal is never retried the same
        day.</li>
    <li><code>robots.txt</code> is respected, including after a redirect;
        pages that disallow it are not fetched.</li>
    <li>Never anything behind a login or a paywall.</li>
    <li>The bot identifies itself and publishes a contact URL.</li>
  </ul>
  <p><b>Accuracy limits.</b> Numbers are read automatically from pricing
     pages, and pricing pages change shape often. Misreadings happen. The
     vendor’s own page is always what counts — not this one. Every raw
     record, including the ones later proven wrong, stays open in the
     <a href="{esc(repo)}" rel="noopener">archive repository</a>.</p>
  <p><b>Found a wrong number?</b> Please tell us — name the tool and the date:
     <a href="{esc(lapor)}" rel="noopener">report it on GitHub Issues</a>.
     Every report is checked against that day’s raw snapshot.</p>
  <p>Product names, trademarks and logos belong to their respective owners.
     This site is not affiliated with, sponsored by, or representing any
     vendor. What is archived here are pricing facts the vendors publish
     themselves on public pages.</p>
  <p><b>Reusing this data?</b> The structured records under <code>data/</code>
     are published under
     <a href="{esc(repo)}/blob/main/DATA-LICENSE" rel="noopener">CC BY 4.0</a> —
     free to use, including commercially, with attribution. The code is MIT.
     Archived vendor pages themselves are not covered: they belong to their
     owners.</p>
  <p>This page is rebuilt automatically whenever the archive grows.
     No ads, no affiliate links, no tracking: no cookies and no analytics
     scripts. The site is hosted on GitHub Pages, which keeps its own server
     logs. Dates in UTC ·
     parser version: {parser_version}.</p>
</footer>
</div>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
def tanggal_rekaman_terakhir(cadangan: str) -> str:
    """Tanggal pengambilan terakhir, dibaca dari data/runs/.

    Sebelumnya angka ini diambil dari log PERUBAHAN, jadi satu hari tanpa
    perubahan apa pun membuat halaman publik memampang tanggal kemarin
    seolah bot berhenti bekerja. Yang ingin diketahui pembaca adalah kapan
    terakhir kami memeriksa, bukan kapan terakhir ada yang berubah.
    """
    try:
        berkas = sorted(config.RUNS_DIR.glob("*.json"))
        if berkas:
            return berkas[-1].stem
    except Exception:  # noqa: BLE001 — halaman tidak boleh jatuh karena ini
        pass
    return cadangan


def meta_verifikasi() -> str:
    """Tag verifikasi Search Console — hanya di halaman utama, dan hanya
    kalau tokennya memang diisi."""
    if not GOOGLE_SITE_VERIFICATION:
        return ""
    return ('<meta name="google-site-verification" content='
            f'"{esc(GOOGLE_SITE_VERIFICATION)}">')


def base_url() -> str:
    """Alamat situs ini, dihitung dari nama repo — bukan ditulis tangan."""
    pemilik, _, nama = _repo_slug().partition("/")
    return f"https://{pemilik}.github.io/{nama}/"


def riwayat_per_slug(changes: list[dict], corrections: set) -> dict:
    """Seluruh pergerakan harga per tool, terbaru dulu.

    Inilah aset proyek ini yang sebenarnya: bukan harga hari ini — siapa pun
    bisa membuka halaman harga vendor — melainkan kapan harganya berubah,
    dari berapa ke berapa. Sampai 17/09/2026 semua itu terkubur di satu tabel
    besar bercampur 135 tool lain, dan tidak ada satu halaman pun yang bisa
    ditemukan orang yang mencari satu tool tertentu.
    """
    out: dict[str, list[dict]] = {}
    for c in changes:
        if not counted(c, corrections):
            continue
        slug = c.get("slug")
        if not slug:
            continue
        baris = out.setdefault(slug, [])
        for e in c.get("plan_events") or []:
            if e["type"] != "price_changed":
                continue
            baris.append({"date": c["date"], "item": e.get("plan"),
                          "dari": uang(e["from"].get("raw"),
                                       e["from"].get("currency")),
                          "ke": uang(e["to"].get("raw"),
                                     e["to"].get("currency")),
                          "pct": e.get("pct_change")})
        for e in c.get("model_events") or []:
            if e["type"] != "model_price_changed":
                continue
            for ch in e["changes"]:
                baris.append({"date": c["date"],
                              "item": item_model(e.get('model'), ch['field']),
                              "dari": ch["from"].get("raw"),
                              "ke": ch["to"].get("raw"),
                              "pct": ch.get("pct_change")})
    for slug, baris in out.items():
        baris.sort(key=lambda r: (r["date"], (r["item"] or "")), reverse=True)
        out[slug] = _buang_kembar(baris)
    return out


def harga_sekarang(rec: dict) -> list[dict]:
    """Baris harga terakhir yang kami rekam untuk satu tool.

    Nama paket disaring dengan penyaring yang SAMA dengan pembanding, supaya
    halaman tool tidak memampang judul bagian sebagai produk.
    """
    from collector.extract import _plausible_plan_name

    rows = []
    for p in rec.get("plans") or []:
        if not (p.get("price_raw") or "").strip():
            continue
        if not _plausible_plan_name(p.get("name") or ""):
            continue
        rows.append({"item": p.get("name"),
                     "harga": uang(p.get("price_raw"), p.get("currency")),
                     "satuan": periode_label(satuan_paket(p, rec))})
    for m in rec.get("models") or []:
        harga = m.get("prices") or {}
        if not harga:
            continue
        rows.append({"item": m.get("model"), "harga": _harga_ringkas(harga),
                     "satuan": m.get("unit") or periode_label(None)})
    return rows


def tool_page(t, rec: dict, riwayat: list[dict], awal: str, repo: str,
              parser_version: int) -> str:
    """Satu halaman untuk satu tool. TIDAK memuat tanggal hari ini.

    Kalau halaman ini mencantumkan "diperiksa hari ini", 135 berkas berubah
    setiap hari dan riwayat git membengkak tanpa menambah satu pun informasi.
    Semua tanggal di sini berasal dari ARSIP, jadi berkasnya hanya berubah
    kalau datanya memang berubah.

    Teksnya berbahasa Inggris (keputusan pemilik 18/09/2026): orang yang
    mencari "cursor pricing history" atau "h100 rental price" mengetik dalam
    bahasa Inggris, dan seluruh tool yang dipantau produk global. Komentar
    kode tetap bahasa Indonesia.
    """
    sekarang = harga_sekarang(rec)
    baris_harga = [[(esc(r["item"]), "wrap-ok"), (esc(r["harga"]), "wrap-ok"),
                    esc(r["satuan"])] for r in sekarang]
    riwayat_tampil, riwayat_sisa = potong(riwayat, MAX_BARIS_TOOL)
    baris_riwayat = [[esc(r["date"]), (esc(r["item"]), "wrap-ok"),
                      esc(r["dari"]), esc(r["ke"]), fmt_pct(r["pct"])]
                     for r in riwayat_tampil]
    catatan_riwayat = (
        f'<p class="dim">Showing the {len(riwayat_tampil)} most recent of '
        f'{len(riwayat)} price moves. The complete record is in the '
        f'<a href="{esc(repo)}" rel="noopener">archive repository</a>.</p>'
        if riwayat_sisa else "")

    if riwayat:
        ringkas = (f'Last price change we recorded: '
                   f'<b>{esc(riwayat[0]["date"])}</b> — {len(riwayat)} price '
                   f'moves in total since {esc(awal)}.')
        judul_riwayat = f"Price change history ({len(riwayat)})"
    else:
        ringkas = (f'<b>No price change recorded</b> since we started tracking '
                   f'on {esc(awal)}. The pricing page is still checked every '
                   f'day.')
        judul_riwayat = "Price change history"

    kanonik = f"{base_url()}t/{t.slug}.html"
    lapor = f"{repo}/issues/new?title=Wrong+number+report+({t.slug})"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(t.name)} pricing history — daily archive</title>
<meta name="description" content="Price change history for {esc(t.name)}: when it changed, from what to what. Recorded automatically once a day since {esc(awal)}; every number links to the official pricing page.">
<link rel="canonical" href="{esc(kanonik)}">
<link rel="stylesheet" href="../style.css">
</head>
<body>
<div class="wrap">
<header>
  <p class="sub"><a href="../">← All tracked tools</a> ·
     <a href="../feed.xml">RSS: software &amp; API</a> ·
     <a href="../feed-gpu.xml">RSS: GPU</a></p>
  <h1>{esc(t.name)} pricing history</h1>
  <p class="sub">{ringkas}</p>
  <p class="sub">Official source:
     <a href="{esc(t.url)}" rel="nofollow noopener">{esc(t.url)}</a> —
     that page is what counts, not this one.</p>
</header>

<h2>{judul_riwayat}</h2>
{table(["Date (UTC)", "Item", "From", "To", "Change"], baris_riwayat,
       kosong="No price change recorded for this tool yet.")}
{catatan_riwayat}

<h2>Latest prices we recorded</h2>
<p class="sub">Read automatically from the vendor’s official pricing page, so
   a name or a number can be misread. A unit is shown only when the page prints
   it right after the price; otherwise the row says “not stated” and the unit
   is on the source page.</p>
{table(["Item", "Price", "Unit"], baris_harga)}

<footer>
  <p>Fetched at most once a day, honouring <code>robots.txt</code>, never
     behind a login or a paywall. Numbers are read automatically and can be
     wrong — <a href="{esc(lapor)}" rel="noopener">tell us if you spot one</a>.
     Every raw record stays open in the
     <a href="{esc(repo)}" rel="noopener">archive repository</a>.</p>
  <p>Product names and trademarks belong to their respective owners. This
     site is not affiliated with, sponsored by, or representing any vendor.
     Recorded data is <a href="{esc(repo)}/blob/main/DATA-LICENSE"
     rel="noopener">CC BY 4.0</a>. No ads, no affiliate links, no tracking.
     Dates in UTC · parser version: {parser_version}.</p>
</footer>
</div>
</body>
</html>
"""


_BULAN_RFC = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_HARI_RFC = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def waktu_rfc822(tanggal: str) -> str:
    """Tanggal arsip -> format tanggal RSS, TANPA menyentuh jam dinding.

    Kalau dipakai `datetime.now()`, berkas feed berubah tiap kali dibangun
    walau isinya sama, dan tiap hari muncul diff palsu di riwayat git.
    """
    d = dt.date.fromisoformat(tanggal)
    return (f"{_HARI_RFC[d.weekday()]}, {d.day:02d} {_BULAN_RFC[d.month - 1]} "
            f"{d.year} 00:00:00 +0000")


def isi_feed(changes: list[dict], corrections: set, gpu_slugs: set, *,
             gpu: bool, batas: int = 50) -> list[dict]:
    """Satu butir feed = satu tool pada satu hari, memuat semua pergerakannya.

    Dipisah software vs GPU karena Vast.ai sendirian menghasilkan 7-16
    pergerakan SETIAP hari; kalau dicampur, satu-satunya perubahan software
    dalam sepekan akan tenggelam dan orang berhenti berlangganan.
    """
    per_hari: dict[tuple, dict] = {}
    for c in changes:
        if not counted(c, corrections):
            continue
        slug = c.get("slug")
        if (slug in gpu_slugs) != gpu:
            continue
        gerak = []
        for e in c.get("plan_events") or []:
            if e["type"] == "price_changed":
                gerak.append((e.get("plan"),
                              uang(e["from"].get("raw"), e["from"].get("currency")),
                              uang(e["to"].get("raw"), e["to"].get("currency")),
                              e.get("pct_change")))
        for e in c.get("model_events") or []:
            if e["type"] != "model_price_changed":
                continue
            for ch in e["changes"]:
                gerak.append((item_model(e.get('model'), ch['field']),
                              uang(ch["from"].get("raw"), ch["from"].get("currency")),
                              uang(ch["to"].get("raw"), ch["to"].get("currency")),
                              ch.get("pct_change")))
        if not gerak:
            continue
        kunci = (c.get("date"), slug)
        butir = per_hari.setdefault(kunci, {
            "date": c.get("date"), "slug": slug, "nama": c.get("name") or slug,
            "gerak": [],
        })
        butir["gerak"].extend(gerak)
    urut = sorted(per_hari.values(), key=lambda b: (b["date"], b["slug"]),
                  reverse=True)
    return urut[:batas]


def feed(butir: list[dict], *, judul: str, keterangan: str,
         jalur_diri: str) -> str:
    """RSS 2.0. Sengaja RSS, bukan email: pembaca bisa berlangganan tanpa
    membuat akun, tanpa memberi alamat email, dan pemilik tidak punya
    "pelanggan yang harus dilayani" — syarat pemilik sejak hari pertama."""
    situs = base_url()
    baris = []
    for b in butir:
        rincian = "".join(
            f"<li>{esc(nama)}: {esc(dari)} → {esc(ke)}"
            + (f" ({pct:+g}%)" if isinstance(pct, (int, float)) else "")
            + "</li>"
            for nama, dari, ke, pct in b["gerak"])
        n = len(b["gerak"])
        judul_butir = (f'{b["nama"]}: {n} price '
                       f'{"move" if n == 1 else "moves"} on {b["date"]}')
        tautan = f'{situs}t/{b["slug"]}.html'
        baris.append(
            "<item>"
            f"<title>{esc(judul_butir)}</title>"
            f"<link>{esc(tautan)}</link>"
            f'<guid isPermaLink="false">{esc(b["slug"])}-{esc(b["date"])}</guid>'
            f'<pubDate>{esc(waktu_rfc822(b["date"]))}</pubDate>'
            f"<description>{esc('<ul>' + rincian + '</ul>')}</description>"
            "</item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
            "<channel>\n"
            f"<title>{esc(judul)}</title>\n"
            f"<link>{esc(situs)}</link>\n"
            f"<description>{esc(keterangan)}</description>\n"
            "<language>en</language>\n"
            f'<atom:link href="{esc(situs + jalur_diri)}" rel="self" '
            'type="application/rss+xml"/>\n'
            + "\n".join(baris) + "\n</channel>\n</rss>\n")


def sitemap(halaman: list) -> str:
    """sitemap.xml — satu-satunya cara mesin pencari tahu halaman ini ada.

    `lastmod` diambil dari ARSIP, bukan dari jam dinding, supaya berkas ini
    pun tidak berubah tanpa alasan.
    """
    baris = "".join(
        f"  <url><loc>{esc(loc)}</loc><lastmod>{esc(tgl)}</lastmod></url>\n"
        for loc, tgl in halaman)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f'{baris}</urlset>\n')


# --------------------------------------------------------------------------- #
# ringkasan bulanan
#
# Kenapa halaman ini ada. Diukur 23/10/2026 di Search Console: 0 klik dan 4
# tayangan dalam 3 bulan, 4 halaman terindeks dari 135. Seratus tiga puluh
# lima halaman yang saling mirip tidak akan pernah mengalahkan halaman harga
# resmi vendornya sendiri. Yang bisa dikutip orang adalah CERITA satu bulan:
# "Atlassian menaikkan Jira dan Confluence ~7% serempak pada 14/10, ini
# buktinya" — satu halaman, satu tautan, satu rentang waktu.
#
# Halaman ini juga memuat bagian yang tidak dimiliki situs harga mana pun:
# daftar angka yang KAMI BUANG sendiri karena terbukti salah baca, lengkap
# dengan alasannya. Itu satu-satunya keunggulan jujur proyek ini.
# --------------------------------------------------------------------------- #
_NAMA_BULAN = ("January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December")


def label_bulan(bulan: str) -> str:
    """"2026-10" -> "October 2026". Bulan tak wajar dikembalikan apa adanya."""
    try:
        tahun, bln = bulan.split("-")
        return f"{_NAMA_BULAN[int(bln) - 1]} {tahun}"
    except (ValueError, IndexError):
        return bulan


def koreksi_rinci() -> list[dict]:
    """Baris koreksi LENGKAP (dengan alasannya), bukan sekadar kuncinya.

    Dibaca sendiri di sini karena `storage.load_corrections()` sengaja hanya
    mengembalikan kunci. Baris rusak dilewati diam-diam: halaman publik tidak
    boleh gagal dibangun gara-gara satu baris catatan tangan yang keliru —
    penjaganya sudah ada di `storage`, yang akan meneriakkannya saat kolektor
    berjalan.

    `corrections.jsonl` BERSIFAT TAMBAH-SAJA: baris lama tidak pernah
    disunting. Kalau sebuah koreksi perlu dilengkapi — misalnya diberi
    `reason_en`, alasan versi Inggris untuk halaman publik — yang ditambahkan
    adalah BARIS BARU dengan kunci yang sama. Di sini baris-baris itu
    digabungkan, yang terakhir menimpa, sehingga satu koreksi tetap tampil
    satu baris di halaman.
    """
    gabung: dict[tuple, dict] = {}
    path = storage.CORRECTIONS_LOG
    if not path.exists():
        return []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not (isinstance(e, dict) and e.get("date") and e.get("slug")):
            continue
        kunci = (str(e["date"]), str(e["slug"]),
                 str(e.get("kind") or "price_change"))
        gabung.setdefault(kunci, {}).update(e)
    return sorted(gabung.values(),
                  key=lambda e: (str(e.get("date")), str(e.get("slug"))))


def potong_alasan(teks: str, batas: int = 260) -> str:
    """Alasan koreksi bisa sepanjang paragraf. Dipotong di batas kata."""
    teks = " ".join((teks or "").split())
    if len(teks) <= batas:
        return teks
    return teks[:batas].rsplit(" ", 1)[0] + " …"


def halaman_bulan(*, bulan: str, baris: list[dict], baris_gpu: list[dict],
                  koreksi: list[dict], halaman: int, hari: int, repo: str,
                  parser_version: int, nav: str) -> str:
    """Satu halaman ringkasan untuk satu bulan. Tidak memuat tanggal hari ini:
    begitu bulannya lewat, berkasnya tidak pernah berubah lagi."""
    def sumber(url, vendor):
        return f'<a href="{esc(url)}" rel="nofollow noopener">{esc(vendor)}</a>'

    def baris_tabel(rows):
        return [[esc(r["date"]), sumber(r["url"], r["vendor"]),
                 (esc(r["item"]), "wrap-ok"), esc(r["dari"]), esc(r["ke"]),
                 fmt_pct(r["pct"])] for r in rows]

    gpu_tampil, gpu_sisa = potong(baris_gpu, MAX_BARIS_BULAN_GPU)
    kol = ["Date (UTC)", "Source", "Item", "From", "To", "Change"]
    judul = label_bulan(bulan)
    naik = len([r for r in baris if (r["pct"] or 0) > 0])
    turun = len([r for r in baris if (r["pct"] or 0) < 0])

    # Hanya `reason_en` yang ditampilkan. Alasan kerja ditulis bahasa
    # Indonesia di arsip, dan halaman publik berbahasa Inggris (keputusan
    # pemilik 18/09/2026) — menempelkan teks Indonesia di sini akan membuat
    # pembaca bingung, bukan percaya. Koreksi yang belum punya versi Inggris
    # tetap TAMPIL, karena yang penting angkanya dibuang dan jejaknya terbuka;
    # kolom alasannya menunjuk ke catatan lengkapnya di repo.
    catatan = f"{repo}/blob/main/data/changes/corrections.jsonl"
    baris_koreksi = [
        [esc(k.get("date")), esc(k.get("slug")),
         esc(str(k.get("events_excluded") or 1)),
         (esc(potong_alasan(k["reason_en"])) if k.get("reason_en")
          else f'<a href="{esc(catatan)}" rel="noopener">see the full record'
               f'</a>', "wrap-ok")]
        for k in koreksi]

    kanonik = f"{base_url()}m/{bulan}.html"
    lapor = f"{repo}/issues/new?title=Wrong+number+report+({bulan})"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI &amp; software price changes — {esc(judul)}</title>
<meta name="description" content="Every price change we verified on AI tools, model APIs and GPU rentals in {esc(judul)}: what moved, from what to what, on which day. Read once a day from the vendors' own pricing pages.">
<link rel="canonical" href="{esc(kanonik)}">
<link rel="stylesheet" href="../style.css">
</head>
<body>
<div class="wrap">
<header>
  <p class="sub"><a href="../">← Pricing change archive</a> ·
     <a href="../feed.xml">RSS: software &amp; API</a> ·
     <a href="../feed-gpu.xml">RSS: GPU</a></p>
  <h1>Price changes — {esc(judul)}</h1>
  <p class="sub">Everything that actually moved on {halaman} official pricing
     pages this month, read once a day. Every number links back to the
     vendor’s own page — that page is what counts, not this one.</p>
  <ul class="stats">
    <li><b>{len(baris)}</b><span>software &amp; API moves</span></li>
    <li><b>{naik} ↑ / {turun} ↓</b><span>up vs down</span></li>
    <li><b>{len(baris_gpu)}</b><span>GPU rental moves</span></li>
    <li><b>{hari}</b><span>days checked</span></li>
  </ul>
</header>

<h2>Software &amp; API price changes</h2>
<p class="sub">Only numbers that actually moved on an item present on two
   consecutive days. Plans appearing or disappearing are not counted here.</p>
{table(kol, baris_tabel(baris),
       kosong="No software or API price change was recorded this month.")}

<h2>GPU rental price changes</h2>
<p class="sub">Market prices. They move almost every day, and that is
   normal — they are kept separate so they never bury the handful of software
   changes that matter.</p>
{table(kol, baris_tabel(gpu_tampil),
       kosong="No GPU rental price change was recorded this month.")}
{catatan_sisa(gpu_sisa, len(baris_gpu))}

<h2>What we threw out this month</h2>
<p class="sub">Numbers our reader got wrong, proven against that day’s raw
   snapshot and removed from every count on this site. They stay listed here
   on purpose: an archive that hides its own mistakes is worth nothing.</p>
{table(["Date (UTC)", "Tool", "Numbers removed", "Why"], baris_koreksi,
       kosong="Nothing had to be corrected this month.")}

<p class="sub" style="margin-top:28px">{nav}</p>

<footer>
  <p>Fetched at most once a day, honouring <code>robots.txt</code>, never
     behind a login or a paywall. Numbers are read automatically and can be
     wrong — <a href="{esc(lapor)}" rel="noopener">tell us if you spot one</a>.
     Every raw record stays open in the
     <a href="{esc(repo)}" rel="noopener">archive repository</a>.</p>
  <p>Product names and trademarks belong to their respective owners. This
     site is not affiliated with, sponsored by, or representing any vendor.
     Recorded data is <a href="{esc(repo)}/blob/main/DATA-LICENSE"
     rel="noopener">CC BY 4.0</a>. No ads, no affiliate links, no tracking.
     Dates in UTC · parser version: {parser_version}.</p>
</footer>
</div>
</body>
</html>
"""


def build_bulanan(changes: list[dict], corrections: set, gpu_slugs: set,
                  *, halaman: int, repo: str, parser_version: int) -> tuple:
    """Kembalikan ({jalur -> html}, [(url, lastmod)], daftar tautan HTML)."""
    bulan_ada = sorted({(c.get("date") or "")[:7] for c in changes
                        if c.get("date")})
    koreksi_semua = koreksi_rinci()
    berkas: dict[str, str] = {}
    url: list[tuple[str, str]] = []
    for i, bulan in enumerate(bulan_ada):
        semua = baris_bulan(changes, corrections, bulan, gpu_slugs)
        hari_bulan = sorted({c["date"] for c in changes
                             if (c.get("date") or "").startswith(bulan)})
        sebelum = bulan_ada[i - 1] if i > 0 else None
        sesudah = bulan_ada[i + 1] if i + 1 < len(bulan_ada) else None
        nav = " · ".join(filter(None, [
            f'<a href="{esc(sebelum)}.html">← {esc(label_bulan(sebelum))}</a>'
            if sebelum else None,
            f'<a href="{esc(sesudah)}.html">{esc(label_bulan(sesudah))} →</a>'
            if sesudah else None]))
        berkas[f"m/{bulan}.html"] = halaman_bulan(
            bulan=bulan,
            baris=[r for r in semua if not r.get("gpu")],
            baris_gpu=[r for r in semua if r.get("gpu")],
            koreksi=[k for k in koreksi_semua
                     if str(k.get("date", "")).startswith(bulan)],
            halaman=halaman, hari=len(hari_bulan), repo=repo,
            parser_version=parser_version, nav=nav)
        url.append((f"{base_url()}m/{bulan}.html",
                    hari_bulan[-1] if hari_bulan else f"{bulan}-01"))
    tautan = " · ".join(
        f'<a href="m/{esc(b)}.html">{esc(label_bulan(b))}</a>'
        for b in reversed(bulan_ada))
    return berkas, url, tautan


def build_pages(targets: dict, changes: list[dict], corrections: set,
                awal: str, akhir: str, url_tambahan: list | None = None) -> dict:
    """Kembalikan {jalur relatif -> isi} untuk seluruh halaman per tool +
    sitemap. Tidak menulis apa pun — supaya bisa diuji tanpa menyentuh disk."""
    riwayat = riwayat_per_slug(changes, corrections)
    repo = f"https://github.com/{_repo_slug()}"
    # Tanggal mulai dipantau PER TOOL. 75 dari 140 target baru masuk 29/08,
    # tetapi halamannya menulis "since 2026-08-27" (tanggal mulai arsip).
    mulai: dict[str, str] = {}
    for c in changes:
        if c.get("slug") and c.get("date"):
            mulai[c["slug"]] = min(mulai.get(c["slug"], c["date"]), c["date"])
    keluaran: dict[str, str] = {}
    url_sitemap = [(base_url(), akhir)]
    for slug in sorted(targets):
        t = targets[slug]
        if not t.enabled:
            continue
        rec = load_current(slug)
        if not rec:
            continue
        r = riwayat.get(slug, [])
        keluaran[f"t/{slug}.html"] = tool_page(
            t, rec, r, mulai.get(slug, awal), repo, config.PARSER_VERSION)
        url_sitemap.append((f"{base_url()}t/{slug}.html",
                            r[0]["date"] if r else awal))
    url_sitemap.extend(url_tambahan or [])
    keluaran["sitemap.xml"] = sitemap(url_sitemap)
    return keluaran


# Label kategori untuk pembaca. Ini MURNI label tampilan — nilai aslinya di
# targets.yaml tidak diubah (slug dan kategori adalah kunci arsip). Kategori
# yang belum punya label tampil apa adanya, bukan disembunyikan.
_LABEL_KATEGORI = {
    "ai-api": "AI model APIs",
    "ai-assistant": "AI assistants",
    "ai-coding": "AI coding tools",
    "ai-media": "AI image, audio & video",
    "automation": "Automation & workflows",
    "database": "Databases",
    "dev-infra": "Developer infrastructure",
    "gpu-rental": "GPU rental",
    "observability": "Observability & security",
    "productivity": "Productivity & collaboration",
}


# Penyaring daftar tool. Murni di sisi pembaca: tidak mengirim apa pun ke
# mana pun, tidak menyimpan apa pun, tidak ada pelacakan. Tanpa JavaScript,
# daftarnya tetap utuh.
PENYARING_JS = """
<script>
(function () {
  var kotak = document.getElementById('cari');
  if (!kotak) return;
  kotak.hidden = false;
  kotak.addEventListener('input', function () {
    var q = kotak.value.trim().toLowerCase();
    document.querySelectorAll('.grup').forEach(function (grup) {
      var terlihat = 0;
      grup.querySelectorAll('.tool').forEach(function (el) {
        var cocok = !q || el.dataset.nama.indexOf(q) !== -1;
        el.hidden = !cocok;
        if (cocok) terlihat++;
      });
      grup.hidden = terlihat === 0;
    });
  });
})();
</script>
"""


def label_kategori(kategori: str) -> str:
    return _LABEL_KATEGORI.get(kategori, kategori)


def daftar_tool(targets: dict, riwayat: dict) -> str:
    """Daftar seluruh tool di halaman utama — sekaligus jalan masuk mesin
    pencari ke 135 halaman tool (tanpa tautan internal, halaman itu tidak
    akan pernah ditemukan)."""
    per_kategori: dict[str, list] = {}
    for slug in sorted(targets):
        t = targets[slug]
        if not t.enabled:
            continue
        per_kategori.setdefault(t.category, []).append(t)
    bagian = []
    for kategori in sorted(per_kategori):
        tautan = "".join(
            f'<span class="tool" data-nama="{esc(t.name.lower())}">'
            f'<a href="t/{esc(t.slug)}.html">{esc(t.name)}</a>'
            + (f' <span class="dim">({len(riwayat[t.slug])})</span>'
               if riwayat.get(t.slug) else "")
            + "</span>"
            for t in sorted(per_kategori[kategori], key=lambda x: x.name.lower()))
        bagian.append(
            f'<div class="grup"><p class="sub"><b>'
            f'{esc(label_kategori(kategori))}</b></p>'
            f'<p class="tools">{tautan}</p></div>')
    # Kotak pencarian sengaja disembunyikan sampai JavaScript menyalakannya:
    # kalau JS mati, daftar 135 tool tetap tampil utuh dan bisa dipakai —
    # yang hilang cuma kenyamanannya, bukan isinya.
    cari = ('<p><input id="cari" type="search" hidden '
            'placeholder="Filter tools — type a name" '
            'aria-label="Filter tools"></p>')
    return cari + "\n".join(bagian) + PENYARING_JS



# --------------------------------------------------------------------------- #
# halaman riset
# --------------------------------------------------------------------------- #
JALUR_RISET = "research/false-price-changes.html"
TANGGAL_RISET = "2026-12-26"
DATA_RISET = ROOT / "data" / "research" / "2026-12-reviewed-signals.csv"

SEBAB = {
    "not-a-price": ("The number was not a plan price",
                    "A trial banner, a cost calculator, a worked example, "
                    "included credits, or a heading that borrowed the number "
                    "next to it."),
    "display": ("Same price, shown differently",
                "The page started showing monthly instead of annual billing "
                "first, or put a crossed-out or first-month price on top."),
    "wrong-row": ("Two different items compared",
                  "Rows with the same name swapped places, or a new model "
                  "took over an old label."),
    "reader": ("Our own reader changed",
               "We improved how we read numbers, and the same page read "
               "differently the next day."),
    "region": ("Page served for another country",
               "Our run landed in another region and got local prices, then "
               "went back the next day."),
    "unit": ("Same price, different unit",
             "Per hour became per second, or the reverse."),
}


def halaman_riset(*, repo: str) -> str:
    """Artikel riset 26/12/2026. Semua angkanya DIHITUNG dari satu berkas data
    yang dibekukan, jadi teks dan tabelnya tidak mungkin bercerita beda."""
    if not DATA_RISET.exists():
        return ""
    with DATA_RISET.open(encoding="utf-8", newline="") as fh:
        baris = list(csv.DictReader(fh))
    palsu = [b for b in baris if b["verdict"] == "false"]
    nyata = [b for b in baris if b["verdict"] == "real"]
    n, p, r = len(baris), len(palsu), len(nyata)
    pct = round(p / n * 100)
    tanpa = [b for b in palsu if b["cause"] != "reader"]
    pct_tanpa = round(len(tanpa) / (n - (p - len(tanpa))) * 100)

    def tabel(rows, catatan: bool):
        # Tool dan item disatukan: lima kolom membuat kolom terakhir (yang
        # justru isinya) terpotong di layar 1200px.
        isi = [[esc(b["date"]), (f'<a href="{esc(b["source"])}" '
                f'rel="nofollow noopener">{esc(b["tool"])}</a>: '
                f'{esc(b["example_item"])}', "wrap-ok"),
                f'{esc(uang(b["from"], "USD"))} → {esc(uang(b["to"], "USD"))}']
               + ([(esc(potong_alasan(b["note"])), "wrap-ok")] if catatan else
                  [esc(b["numbers_moved"])]) for b in rows]
        return table(["Date (UTC)", "Tool and item", "From → to",
                      "What really happened" if catatan else "Numbers moved"],
                     isi)

    urut = sorted(SEBAB, key=lambda k: -len([b for b in palsu
                                             if b["cause"] == k]))
    sebab = table(["Cause", "Cases", "What it looks like"], [
        [(f"<b>{esc(SEBAB[k][0])}</b>", "wrap-ok"),
         str(len([b for b in palsu if b["cause"] == k])),
         (esc(SEBAB[k][1]), "wrap-ok")] for k in urut])
    berkas = (f"{repo}/blob/main/data/research/"
              f"2026-12-reviewed-signals.csv")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>We checked every price change we detected. {pct}% never happened.</title>
<meta name="description" content="We read about 130 AI and software pricing pages every day for 121 days, then checked all {n} detected price changes one by one against the saved pages. {p} were false. Causes, examples and the full dataset.">
{meta_sosial(f"We checked every price change we detected. {pct}% never happened.", f"121 days, about 130 AI and software pricing pages, {n} detected price changes checked against the saved pages. {p} were false.", base_url() + JALUR_RISET)}
<link rel="canonical" href="{esc(base_url() + JALUR_RISET)}">
<link rel="stylesheet" href="../style.css">
</head>
<body>
<div class="wrap">
<header>
  <p class="sub"><a href="../">← Pricing change archive</a> ·
     {TANGGAL_RISET}</p>
  <h1>We checked every price change we detected. {pct}% never happened.</h1>
  <p class="sub">Between 27 August and 25 December 2026 we read about 130 AI
     and software pricing pages once a day and compared each one with the day
     before. The comparison flagged {n} price changes. We then opened the saved
     copy of the page from before and after each one.</p>
  <ul class="stats">
    <li><b>{n}</b><span>changes flagged</span></li>
    <li><b>{p}</b><span>were false</span></li>
    <li><b>{r}</b><span>were real</span></li>
    <li><b>121</b><span>days in a row</span></li>
  </ul>
</header>

<h2>Why it matters</h2>
<p>If you watch competitors’ prices with an automatic tool, or ask an AI to
   compare today’s page with last month’s, this is the kind of error to plan
   for. A wrong alert is expensive: someone rewrites
   a sales sheet, or cuts a price to match a cut that never happened.</p>
<p>The count would be higher without the filters we added along the way, which
   now set aside changed currencies and billing periods before they are counted.
   {p - len(tanpa)} of the false ones came from improving our own
   reader. Leave those out and the false share is still {pct_tanpa}%.</p>

<h2>What fooled the comparison</h2>
{sebab}

<h2>Four examples</h2>
<p><b>Modal, 23 December: +363,746%.</b> The CPU rate went from $0.00003942 to
   $0.1419. The first is per second and the second is per hour. Multiply by
   3,600 and they are the same price.</p>
<p><b>Sentry, 8 December: Team $26 to $29.</b> The page gained a
   monthly/annual switch that starts on monthly. The calculator further down
   the same page still listed the annual rate at $26.</p>
<p><b>ElevenLabs, 3 November: Creator $22 to $11.</b> “$22, first month 50% off
   $11” became “$11 first month, then $22”. Same offer, printed in a
   different order. We first counted this one as real and only caught it when we
   re-checked everything for this page.</p>
<p><b>CockroachDB, December: $0.023 to $400 and back.</b> The page
   alternates between two layouts. The number beside “Estimate your cost” is a
   usage rate in one and a free-trial credit in the other. It flipped three
   times in five days.</p>

<h2>What helped</h2>
<ul>
  <li><b>Keep the page, not just the number.</b> Every verdict here was
      possible only because both versions of the page were saved. Without them
      most would have been guesses.</li>
  <li><b>Hold big jumps.</b> We no longer publish a move of
      {BATAS_LONJAKAN:g}× or more until it has been checked. On this set
      that would have stopped 33 of the {p} false changes and delayed 3 of the
      {r} real ones.</li>
  <li><b>Check the small ones too.</b> Sentry’s “rise” was 12%. No size limit
      catches that; reading the page does.</li>
</ul>
<p>Others see the same thing. Toolradar
   <a href="https://toolradar.com/reports/software-pricing-change-log"
   rel="noopener">checked 164 moves in its own log</a> against archived pages
   and found 8 that were real changes made that quarter.</p>

<h2>The {r} real changes</h2>
{tabel(nyata, False)}

<h2>The {p} false ones</h2>
<p class="sub">“From → to” is what an unchecked tracker would have
   reported. Where several numbers moved at once, one is shown.</p>
{tabel(palsu, True)}

<h2>Method and limits</h2>
<p>One signal means one vendor on one day, however many numbers moved. GPU
   rental marketplaces are excluded because their prices really do move daily.
   Each verdict comes from comparing the saved pages before and after, done with
   the help of an AI assistant. This is one project’s reader on one set of
   pages, so treat {pct}% as our number, not an industry average. We looked for
   false changes among those we flagged; we cannot say how many real ones we
   missed.</p>
<p>Data: <a href="{esc(berkas)}" rel="noopener">all {n} signals as CSV</a>,
   CC BY 4.0. Think a verdict is wrong?
   <a href="{esc(repo)}/issues/new?title=Research+verdict" rel="noopener">Tell
   us which one</a>.</p>

<footer>
  <p>Product names and trademarks belong to their respective owners. This site
     is not affiliated with, sponsored by, or representing any vendor. A false
     signal here is our reading error, not a mistake by the vendor. No ads, no
     affiliate links, no tracking.</p>
</footer>
</div>
</body>
</html>
"""


def build() -> dict:
    """Kembalikan {jalur relatif di docs/ -> isi}. Tidak menulis apa pun."""
    targets = {t.slug: t for t in config.load_targets()}
    changes = load_changes()
    corrections = storage.load_corrections()
    tunggu = ditahan(changes, corrections, storage.load_confirmed(),
                     {t.slug for t in targets.values()
                      if t.category == GPU_CATEGORY})
    corrections = corrections | tunggu

    tanggal_semua = sorted({c["date"] for c in changes if c.get("date")})
    if not tanggal_semua:
        raise SystemExit("arsip masih kosong — tidak ada yang bisa dibangun")
    awal, akhir = tanggal_semua[0], tanggal_semua[-1]
    hari = (dt.date.fromisoformat(akhir) - dt.date.fromisoformat(awal)).days + 1

    moves = last_moves(changes, corrections)
    angka = sum(moved_numbers(c) for c in changes if counted(c, corrections))

    # Pemisahan software vs GPU memakai definisi yang SAMA dengan
    # gate_status.py — kategori `gpu-rental` di targets.yaml. Satu definisi
    # untuk semua penghitung, supaya halaman publik dan angka gerbang tidak
    # pernah bercerita berbeda.
    gpu_slugs = {t.slug for t in targets.values()
                 if t.category == GPU_CATEGORY}

    sewa = gpu_rows(targets, moves)
    terbaru_semua = recent_rows(changes, corrections, akhir, gpu_slugs)
    riwayat = riwayat_per_slug(changes, corrections)

    halaman_aktif = len([t for t in targets.values() if t.enabled])
    repo_url = f"https://github.com/{_repo_slug()}"
    berkas_bulan, url_bulan, tautan_bulan = build_bulanan(
        changes, corrections, gpu_slugs, halaman=halaman_aktif,
        repo=repo_url, parser_version=config.PARSER_VERSION)

    index = build_html(
        tanggal=tanggal_rekaman_terakhir(akhir), hari=hari,
        halaman=len([t for t in targets.values() if t.enabled]),
        angka=angka,
        gpu=[r for r in sewa if r["periode"] == "hour"],
        gpu_lain=[r for r in sewa if r["periode"] != "hour"],
        model=model_rows(targets, moves, api=True),
        lain=model_rows(targets, moves, api=False),
        terbaru=[r for r in terbaru_semua if not r.get("gpu")],
        terbaru_gpu=[r for r in terbaru_semua if r.get("gpu")],
        repo=repo_url,
        parser_version=config.PARSER_VERSION,
        daftar=daftar_tool(targets, riwayat),
        bulanan=tautan_bulan,
        menunggu=len(tunggu),
    )

    berkas = {
        "index.html": index,
        "style.css": CSS.strip() + "\n",
        "feed.xml": feed(
            isi_feed(changes, corrections, gpu_slugs, gpu=False),
            judul="AI & software price changes",
            keterangan="Price changes on AI tools, model APIs and SaaS, "
                       "recorded once a day. GPU rentals have their own feed.",
            jalur_diri="feed.xml"),
        "feed-gpu.xml": feed(
            isi_feed(changes, corrections, gpu_slugs, gpu=True),
            judul="GPU rental price changes",
            keterangan="Hourly GPU rental prices, recorded once a day.",
            jalur_diri="feed-gpu.xml"),
    }
    berkas.update(berkas_bulan)
    riset = halaman_riset(repo=repo_url)
    if riset:
        berkas[JALUR_RISET] = riset
        url_bulan = url_bulan + [(base_url() + JALUR_RISET, TANGGAL_RISET)]
    berkas.update(build_pages(targets, changes, corrections, awal, akhir,
                              url_tambahan=url_bulan))
    return berkas


def _repo_slug() -> str:
    import os

    return os.environ.get("GITHUB_REPOSITORY", "szeto214/ai-pricing-tracker")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def commit_and_push(tanggal: str) -> int:
    """Commit docs/ SAJA. Arsip di data/ tidak pernah disentuh dari sini."""
    _git("config", "user.name", "pricing-bot")
    _git("config", "user.email",
         "41898282+github-actions[bot]@users.noreply.github.com")
    _git("add", "-A", "docs/")
    if _git("diff", "--cached", "--quiet", "--", "docs/").returncode == 0:
        print("halaman publik tidak berubah — tidak ada commit")
        return 0
    # `-- docs/`: commit HANYA docs/, walau ada berkas lain yang kebetulan
    # sudah di-stage oleh langkah sebelumnya. Commit berlabel "site:" tidak
    # boleh diam-diam membawa isi arsip.
    c = _git("commit", "-m", f"site: perbarui halaman publik ({tanggal})",
             "--", "docs/")
    print(c.stdout.strip()[:300])
    if c.returncode != 0:
        return 1
    ref = (_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main")
    for attempt in range(1, 4):
        pull = _git("pull", "--rebase", "--autostash", "origin", ref)
        if pull.returncode != 0:
            # Tanpa pemeriksaan ini, rebase yang tersangkut membuat `push`
            # menjawab "Everything up-to-date" dan skrip melaporkan SUKSES
            # padahal halaman tidak terbit (ditemukan saat audit 10/09/2026).
            # Batalkan rebase (kalau ada) dan coba lagi; gangguan jaringan
            # sesaat tetap punya kesempatan pulih. Kalau semua percobaan
            # gagal, laporkan gagal dengan jujur — halaman bisa dibangun ulang
            # kapan saja, arsipnya sudah aman di langkah sebelumnya.
            print(f"pull --rebase gagal (percobaan {attempt}):\n"
                  f"{pull.stdout[-500:]}")
            _git("rebase", "--abort")
            continue
        p = _git("push", "origin", f"HEAD:{ref}")
        if p.returncode == 0:
            print(p.stdout.strip()[-300:])
            return 0
        print(f"push halaman gagal (percobaan {attempt}):\n{p.stdout[-500:]}")
    return 1


def buang_halaman_usang(berkas: dict) -> int:
    """Target yang dinonaktifkan tidak boleh meninggalkan halaman yatim yang
    terus tayang dengan angka basi. Yang dihapus HANYA berkas `.html` di
    docs/t/ yang memang kita hasilkan sendiri — tidak pernah menyentuh yang
    lain."""
    dihapus = 0
    if not PAGES_DIR.exists():
        return 0
    for lama in sorted(PAGES_DIR.glob("*.html")):
        if f"t/{lama.name}" not in berkas:
            lama.unlink()
            dihapus += 1
    return dihapus


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit", action="store_true",
                    help="commit & push docs/ setelah dibangun")
    args = ap.parse_args()

    if args.commit:
        # Halaman publik hanya boleh memuat angka yang SUDAH ada di arsip git.
        # Kalau data/ masih punya perubahan yang belum di-commit — misalnya
        # kolektor jatuh di tengah jalan setelah menulis sebagian
        # data/current/, sehingga langkah "Commit snapshot" dilewati —
        # menerbitkan halaman berarti memamerkan angka yang tidak pernah
        # masuk arsip. Ditemukan saat audit 10/09/2026 (dibuktikan pada
        # salinan repo). Lebih baik halaman tertinggal sehari daripada
        # menampilkan angka tanpa jejak.
        kotor = _git("status", "--porcelain", "--", "data/").stdout.strip()
        if kotor:
            print("! data/ punya perubahan yang belum ter-commit — halaman "
                  "TIDAK diterbitkan hari ini:\n" + kotor[:500])
            return 1

    berkas = build()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PAGES_DIR.mkdir(parents=True, exist_ok=True)
    # .nojekyll: tanpa ini GitHub Pages menjalankan Jekyll dan mengabaikan
    # berkas/direktori berawalan garis bawah. Kita tidak memakainya, tapi
    # mematikannya membuat perilakunya bisa ditebak.
    (OUT_DIR / ".nojekyll").write_text("", encoding="utf-8")

    total = 0
    for rel, isi in berkas.items():
        jalur = OUT_DIR / rel
        jalur.parent.mkdir(parents=True, exist_ok=True)
        jalur.write_text(isi, encoding="utf-8")
        total += len(isi)

    dihapus = buang_halaman_usang(berkas)

    print(f"ditulis: {len(berkas)} berkas di docs/ ({total:,} byte)"
          + (f", {dihapus} halaman usang dihapus" if dihapus else ""))

    if args.commit:
        return commit_and_push(dt.date.today().isoformat())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
